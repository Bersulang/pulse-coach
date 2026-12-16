from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select

from app.agent.orchestrator import handle_coach_message
from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter, build_proactive_card, render_feishu_card
from app.common.exceptions import AppException, ErrorCode
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    DailySessionOverride,
    DietLog,
    EventIdempotencyLog,
    User,
)
from app.core.proactive import dispatch_morning_checkin
from app.core.repository import (
    ensure_user,
    get_user_profile,
    upsert_user_profile,
)
from app.projections.calendar import CalendarProjector, find_reschedule_candidates
from app.projections.calendar_client import BusyInterval, CalendarEventInput
from app.projections.capabilities import CapabilityUnavailable, is_capability_unavailable
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.asr import MAX_AUDIO_BYTES, transcribe_audio
from app.tools.metabolism import build_goal_policy


async def _cleanup_m3c_user(user_id: str, extra_idem_keys: list[str] | None = None) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{user_id}%")))
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.like(f"%:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"%:{user_id}")
            )
        )
        if extra_idem_keys:
            await session.execute(
                delete(EventIdempotencyLog).where(
                    EventIdempotencyLog.idempotency_key.in_(extra_idem_keys)
                )
            )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


def _sample_profile(
    *,
    tz: str = "Asia/Shanghai",
    preferred_time: str = "19:00",
    session_minutes: int = 60,
) -> UserProfile:
    return UserProfile(
        gender="male",
        age=28,
        height_cm=175.0,
        weight_kg=75.0,
        goal="fat_loss",
        days_per_week=3,
        cooking_condition="self_cook",
        timezone=tz,
        baseline_sleep_hours=7.5,
        preferred_training_time=preferred_time,
        session_minutes=session_minutes,
        parq_confirmed=True,
        medical_red_flags=[],
    )


def _sample_workout_plan(weekdays: tuple[int, ...] = (1, 3, 5)) -> WorkoutPlan:
    return WorkoutPlan(
        summary="三分化抗阻训练计划",
        weekly_schedule=[
            DailyWorkout(
                day_index=d,
                focus=f"训练日{d}",
                exercises=[
                    ExerciseItem(
                        exercise_id="barbell_bench_press",
                        name="杠铃卧推",
                        target_muscles=["chest", "triceps"],
                        sets=4,
                        reps_min=8,
                        reps_max=10,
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
    preferred_time: str = "19:00",
    session_minutes: int = 60,
    weekdays: tuple[int, ...] = (1, 3, 5),
    is_sandbox: bool = False,
) -> str:
    profile = _sample_profile(
        tz=tz,
        preferred_time=preferred_time,
        session_minutes=session_minutes,
    )
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(weekdays=weekdays)
    diet_plan = DietPlan(
        target_calories=2000.0,
        actual_calories=2000.0,
        protein_g=140.0,
        carbs_g=200.0,
        fat_g=60.0,
        meals=[],
    )
    plan_id = f"pln_{uuid4().hex[:12]}"
    async with AsyncSessionLocal() as session:
        await ensure_user(session, user_id, is_sandbox=is_sandbox)
        await upsert_user_profile(session, user_id, profile)
        session.add(
            ActivePlan(
                id=plan_id,
                user_id=user_id,
                thread_id=f"thr_{uuid4().hex[:10]}",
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


def _local_interval(
    d: date,
    tz_name: str,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    *,
    event_id: str | None = None,
) -> BusyInterval:
    tz = ZoneInfo(tz_name)
    s = datetime(d.year, d.month, d.day, start_hm[0], start_hm[1], tzinfo=tz).astimezone(UTC)
    e = datetime(d.year, d.month, d.day, end_hm[0], end_hm[1], tzinfo=tz).astimezone(UTC)
    return BusyInterval(start=s, end=e, event_id=event_id)


class _FakeCalendarClient:
    def __init__(
        self,
        *,
        busy_intervals: list[BusyInterval] | None = None,
        freebusy_unavailable: bool = False,
    ) -> None:
        self._seq = 0
        self.events: dict[tuple[str, str], CalendarEventInput] = {}
        self.busy_intervals: list[BusyInterval] = list(busy_intervals or [])
        self.freebusy_unavailable = freebusy_unavailable
        self.freebusy_calls = 0

    async def create_calendar(self, summary: str, *, description: str = "") -> str:
        self._seq += 1
        return f"cal_m3c_{self._seq}"

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        self._seq += 1
        eid = f"evt_m3c_{self._seq}"
        self.events[(calendar_id, eid)] = event
        return eid

    async def update_event(
        self, calendar_id: str, event_id: str, event: CalendarEventInput
    ) -> None:
        self.events[(calendar_id, event_id)] = event

    async def delete_event(self, calendar_id: str, event_id: str) -> None:
        self.events.pop((calendar_id, event_id), None)

    async def add_attendee(
        self,
        calendar_id: str,
        event_id: str,
        open_id: str,
        *,
        need_notification: bool = False,
    ) -> None:
        return None

    async def query_freebusy(
        self,
        open_id: str,
        start: datetime,
        end: datetime,
    ) -> list[BusyInterval]:
        self.freebusy_calls += 1
        if self.freebusy_unavailable:
            raise CapabilityUnavailable("freebusy", "no freebusy scope", code=99991672)
        return list(self.busy_intervals)


class _FakeFeishuAdapter(FeishuChannelAdapter):
    def __init__(
        self,
        *,
        owner_open_id: str = "",
        is_sandbox: bool = True,
        calendar_projector: CalendarProjector | None = None,
        audio_bytes: bytes | None = b"OggS\x00fake-opus-payload",
        transcript: str | None = None,
        fail_reaction: bool = False,
    ) -> None:
        self.app_id = "cli_m3c_fake"
        self._app_secret = "secret_m3c_fake"
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self._workbook_projector = None
        self._calendar_projector = calendar_projector
        self._audio_bytes = audio_bytes
        self._transcript = transcript
        self._fail_reaction = fail_reaction
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self.reactions: list[tuple[str, str]] = []
        self._seq = 0

    async def add_message_reaction(self, message_id: str, emoji_type: str = "EYES") -> bool:
        self.reactions.append((message_id, emoji_type))
        if self._fail_reaction:
            raise RuntimeError("模拟表情接口临时失败")
        return True

    async def send_text(self, target_id: str, text: str) -> str | None:
        self._seq += 1
        return f"om_txt_{self._seq}"

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        self._seq += 1
        msg_id = f"om_card_{self._seq}_{uuid4().hex[:6]}"
        self.sent_cards.append((target_id, msg_id, card))
        return msg_id

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        self.updated_cards.append((message_id, card))
        return True

    async def download_audio_resource(self, message_id: str, file_key: str) -> bytes | None:
        return self._audio_bytes

    async def _transcribe_audio(self, audio_bytes: bytes) -> str:
        if self._transcript is not None:
            return self._transcript
        return await super()._transcribe_audio(audio_bytes)


# =============================================================================
# 1. 忙闲纯算法：冲突候选 ≤2、不重叠、避开静默期、排除自身训练日程、跨时区（含 LA）
# =============================================================================


def test_m3c_freebusy_candidate_algorithm_quiet_hours_own_event_and_la_tz() -> None:
    mon = date(2026, 5, 4)

    # 1. 18:30-20:30 有会议 -> 17:30(-90m) 与 20:30(+90m) 为最近的两个完整 60min 空闲段
    busy = [
        _local_interval(mon, "Asia/Shanghai", (18, 30), (20, 30)),
    ]
    sug = find_reschedule_candidates(
        local_date=mon,
        tz_name="Asia/Shanghai",
        planned_time="19:00",
        session_minutes=60,
        busy_intervals=busy,
    )
    assert sug is not None
    assert sug.original_time == "19:00"
    assert len(sug.candidates) == 2
    assert sug.candidates == ("17:30", "20:30")

    # 2. 静默期（07:00-07:30 与 22:30+）不选：08:00-22:00 满，仅 07:00-08:00 空 -> 返回 None
    packed_busy = [_local_interval(mon, "Asia/Shanghai", (8, 0), (22, 0))]
    sug_quiet = find_reschedule_candidates(
        local_date=mon,
        tz_name="Asia/Shanghai",
        planned_time="19:00",
        session_minutes=60,
        busy_intervals=packed_busy,
    )
    assert sug_quiet is None

    # 3. 训练日程本身不算冲突（按 event_id 排除 & 按时间完全一致排除）
    own_by_id = [_local_interval(mon, "Asia/Shanghai", (19, 0), (20, 0), event_id="evt_own_1")]
    assert (
        find_reschedule_candidates(
            local_date=mon,
            tz_name="Asia/Shanghai",
            planned_time="19:00",
            session_minutes=60,
            busy_intervals=own_by_id,
            own_event_id="evt_own_1",
        )
        is None
    )

    own_by_time = [_local_interval(mon, "Asia/Shanghai", (19, 0), (20, 0))]
    assert (
        find_reschedule_candidates(
            local_date=mon,
            tz_name="Asia/Shanghai",
            planned_time="19:00",
            session_minutes=60,
            busy_intervals=own_by_time,
            exclude_own_exact_match=True,
        )
        is None
    )

    # 4. 跨时区：America/Los_Angeles（PDT UTC-7），18:30-19:30 冲突，最近空闲为 19:30 与 20:00
    la_busy = [_local_interval(mon, "America/Los_Angeles", (18, 30), (19, 30))]
    la_sug = find_reschedule_candidates(
        local_date=mon,
        tz_name="America/Los_Angeles",
        planned_time="19:00",
        session_minutes=60,
        busy_intervals=la_busy,
    )
    assert la_sug is not None
    assert la_sug.candidates == ("19:30", "20:00")


# =============================================================================
# 2. 忙闲集成：晨间问候 & 提交准备度卡触发、无冲突不展示、无权限静默跳过、点击改期与改选幂等
# =============================================================================


async def test_m3c_freebusy_reschedule_e2e_silent_degrade_and_la_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_fb_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 周一（训练日）
    wed = date(2026, 5, 6)  # 周三（训练日，保持原偏好时间）
    checkin_card_id = f"om_fb_chk_{suffix}"
    resched_card_2 = f"om_fb_re2_{suffix}"
    idem_keys = [
        f"feishu_morning_checkin:{checkin_card_id}",
        f"feishu_reschedule_candidates:{checkin_card_id}",
        f"feishu_reschedule_action:{checkin_card_id}",
        f"feishu_reschedule_candidates:{resched_card_2}",
        f"feishu_reschedule_action:{resched_card_2}",
    ]
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)

    try:
        # 使用 America/Los_Angeles 时区验证跨时区改期与日历同步
        await _seed_user_plan(
            user_id,
            tz="America/Los_Angeles",
            preferred_time="19:00",
            session_minutes=60,
            weekdays=(1, 3, 5),
        )

        # 1. 无冲突时：晨间问候与提交准备度卡均不出现改期按钮（时钟固定在 2026-05-04 08:00 PDT）
        cal_client = _FakeCalendarClient(busy_intervals=[])
        cal_projector = CalendarProjector(
            cal_client,
            clock=lambda: datetime(2026, 5, 4, 15, 0, tzinfo=UTC),
        )
        async with AsyncSessionLocal() as session:
            await cal_projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        async with AsyncSessionLocal() as session:
            no_conflict = await cal_projector.suggest_reschedule_for_day(session, user_id, mon)
            assert no_conflict is None

        # 2. 19:00-20:00 LA 存在会议冲突 -> 07:30 晨间问候卡片附带 ≤2 个改期按钮（value 仅带序号）
        cal_client.busy_intervals = [
            _local_interval(mon, "America/Los_Angeles", (18, 30), (20, 0)),
        ]
        pushed_morning: list[tuple[str, str, dict[str, Any]]] = []

        async def _capture_morning(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            pushed_morning.append((uid, etype, payload))
            return resched_card_2

        async with AsyncSessionLocal() as session:
            # 2026-05-04 07:35 PDT = 2026-05-04 14:35 UTC
            m_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 14, 35, tzinfo=UTC),
                notify_fn=_capture_morning,
                freebusy_suggester=cal_projector.suggest_reschedule_for_day,
            )
            await session.commit()
            assert m_evt is not None and m_evt.sent is True
        assert len(pushed_morning) == 1
        m_payload = pushed_morning[0][2]
        assert m_payload["reschedule_original_time"] == "19:00"
        assert m_payload["reschedule_candidates"] == ["20:00", "17:30"]

        m_rendered = render_feishu_card(
            build_proactive_card("morning_checkin", "早安", payload=m_payload)
        )
        resched_btns = [el for el in m_rendered["body"]["elements"] if el.get("tag") == "button"]
        assert len(resched_btns) == 2
        assert resched_btns[0]["behaviors"][0]["value"] == {
            "action_id": "reschedule_today",
            "candidate_idx": 0,
        }

        # 3. 晨间问候提交后生成的准备度卡同样附带冲突提示与改期按钮
        adapter = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=False,
            calendar_projector=cal_projector,
        )
        ready_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=checkin_card_id,
            action_id="morning_checkin_submit",
            value={"action_id": "morning_checkin_submit", "local_date": mon.isoformat()},
            form_value={
                "sleep_bucket": "7-8",
                "subjective_energy": "4",
                "discomfort": ["none"],
            },
        )
        assert ready_card is not None
        assert "19:00" in ready_card.markdown_body and "冲突" in ready_card.markdown_body
        r_resched_actions = [a for a in ready_card.actions if a.action_id == "reschedule_today"]
        assert len(r_resched_actions) == 2
        assert r_resched_actions[0].payload == {"candidate_idx": 0}

        # 4. 点击第 1 个候选（20:00）-> 仅修改周一覆盖时间、偏好不变、重复点击幂等
        moved1 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=checkin_card_id,
            action_id="reschedule_today",
            value={"action_id": "reschedule_today", "candidate_idx": 0},
        )
        assert moved1 is not None and "已改到 **20:00**" in moved1.markdown_body
        dup_move = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=checkin_card_id,
            action_id="reschedule_today",
            value={"action_id": "reschedule_today", "candidate_idx": 1},
        )
        assert dup_move is None

        # 同日另一张卡片改选第 2 个候选（17:30）-> 最后一次为准
        moved2 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=resched_card_2,
            action_id="reschedule_today",
            value={"action_id": "reschedule_today", "candidate_idx": 1},
        )
        assert moved2 is not None and "已改到 **17:30**" in moved2.markdown_body

        # 同步日历：验证仅周一改为 17:30 LA，周三仍为 19:00 LA，且 preferred_training_time 不变
        async with AsyncSessionLocal() as session:
            ovr = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == mon,
                    )
                )
            ).scalar_one()
            assert ovr.start_time == "17:30"
            prof = await get_user_profile(session, user_id)
            assert prof is not None and prof.preferred_training_time == "19:00"

            await cal_projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        tz_la = ZoneInfo("America/Los_Angeles")
        mon_ev = [
            ev
            for ev in cal_client.events.values()
            if datetime.fromtimestamp(ev.start_timestamp, tz=tz_la).date() == mon
        ]
        wed_ev = [
            ev
            for ev in cal_client.events.values()
            if datetime.fromtimestamp(ev.start_timestamp, tz=tz_la).date() == wed
        ]
        assert len(mon_ev) == 1
        assert (
            datetime.fromtimestamp(mon_ev[0].start_timestamp, tz=tz_la).strftime("%H:%M") == "17:30"
        )
        assert len(wed_ev) == 1
        assert (
            datetime.fromtimestamp(wed_ev[0].start_timestamp, tz=tz_la).strftime("%H:%M") == "19:00"
        )

        # 5. 忙闲能力不可用 -> 静默跳过，不发说明卡片，标记 freebusy 不可用
        notified_degrade: list[CoachCard] = []

        async def _degrade_notifier(oid: str, card: CoachCard) -> str:
            notified_degrade.append(card)
            return "om_should_not_send"

        unavail_client = _FakeCalendarClient(freebusy_unavailable=True)
        unavail_proj = CalendarProjector(
            unavail_client,
            notifier=_degrade_notifier,
            clock=lambda: datetime(2026, 5, 6, 15, 0, tzinfo=UTC),
        )
        async with AsyncSessionLocal() as session:
            sug_u = await unavail_proj.suggest_reschedule_for_day(session, user_id, wed)
            assert sug_u is None
            assert await is_capability_unavailable(session, user_id, "freebusy") is True
        assert notified_degrade == []  # 静默跳过，绝不发降级说明卡片
    finally:
        await _cleanup_m3c_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 3. 语音消息：已配置 ASR 回显+安全熔断、未配置指引、超长/超大拒绝、SSRF 拦截、表情失败降级
# =============================================================================


async def test_m3c_voice_asr_flow_safety_limits_ssrf_and_reaction_resilience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_asr_{suffix}"
    user_id = f"feishu_{open_id}"
    msg_ids = [f"om_aud_{i}_{suffix}" for i in range(1, 7)]
    idem_keys = [f"feishu_msg:{m}" for m in msg_ids]

    try:
        await _seed_user_plan(user_id, is_sandbox=True)

        # 1. 未配置 ASR -> 返回「转文字发送」友好指引卡片，不抛错
        monkeypatch.setattr(settings, "asr_api_key", None)
        adapter_unconf = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
        rep_unconf = await adapter_unconf.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_ids[0],
            text="",
            audio_file_key="file_v3_1",
            audio_duration_ms=8000,
        )
        assert rep_unconf is not None
        assert "转文字发送" in adapter_unconf.sent_cards[-1][2].markdown_body
        assert len(adapter_unconf.reactions) == 1

        # 2. 超时长（>60s）与超大小（>10MB）-> 礼貌拒绝
        monkeypatch.setattr(settings, "asr_api_key", SecretStr("sk-asr-test"))
        monkeypatch.setattr(settings, "asr_base_url", "https://api.openai.com/v1")
        rep_long = await adapter_unconf.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_ids[1],
            text="",
            audio_file_key="file_v3_long",
            audio_duration_ms=65000,
        )
        assert rep_long is not None and "60 秒" in rep_long.text

        adapter_big = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=True,
            audio_bytes=b"x" * (MAX_AUDIO_BYTES + 1),
        )
        rep_big = await adapter_big.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_ids[2],
            text="",
            audio_file_key="file_v3_big",
            audio_duration_ms=10000,
        )
        assert rep_big is not None and "10MB" in rep_big.text

        # 3. ASR_BASE_URL 不在白名单 -> transcribe_audio 触发 SSRF_BLOCKED，飞书流程安全拒绝
        monkeypatch.setattr(settings, "asr_base_url", "https://169.254.169.254/v1")
        with pytest.raises(AppException) as exc_info:
            await transcribe_audio(b"OggS-test")
        assert exc_info.value.error == ErrorCode.SSRF_BLOCKED

        adapter_ssrf = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
        rep_ssrf = await adapter_ssrf.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_ids[3],
            text="",
            audio_file_key="file_v3_ssrf",
            audio_duration_ms=5000,
        )
        assert rep_ssrf is not None and "白名单" in adapter_ssrf.sent_cards[-1][2].markdown_body

        # 4. 已配置 ASR + 表情回复失败不影响主流程 + 转写命中医疗安全红线 -> 回显并红色熔断
        monkeypatch.setattr(settings, "asr_base_url", "https://api.openai.com/v1")
        adapter_safe = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=True,
            transcript="我刚刚卧推突然胸口疼头晕",
            fail_reaction=True,
        )
        rep_safe = await adapter_safe.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_ids[4],
            text="",
            audio_file_key="file_v3_safe",
            audio_duration_ms=6000,
        )
        assert rep_safe is not None and rep_safe.intent == "safety_blocked"
        assert len(adapter_safe.reactions) == 1
        assert "我听到的是：我刚刚卧推突然胸口疼头晕" in adapter_safe.sent_cards[0][2].markdown_body
        patched_safe_card = adapter_safe.updated_cards[-1][1]
        assert patched_safe_card.theme == "red"
        assert "我听到的是：我刚刚卧推突然胸口疼头晕" in patched_safe_card.markdown_body
    finally:
        await _cleanup_m3c_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 4. 粗记饮食：文本「今天吃了一碗牛肉面」走粗记确认入账、预算句式不误伤、语音转写走粗记
# =============================================================================


async def test_m3c_rough_diet_text_and_voice_vs_budget_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_rdiet_{suffix}"
    user_id = f"feishu_{open_id}"
    txt_msg_id = f"om_rd_txt_{suffix}"
    aud_msg_id = f"om_rd_aud_{suffix}"
    extra_keys = [f"feishu_msg:{txt_msg_id}", f"feishu_msg:{aud_msg_id}"]
    card_ids_to_clean: list[str] = []

    try:
        await _seed_user_plan(user_id, is_sandbox=True)

        # 1. 「今天吃了多少」「今天还能吃多少」-> 仍严格走预算查询
        async with AsyncSessionLocal() as session:
            b1 = await handle_coach_message(
                session, user_id=user_id, text="今天吃了多少", is_sandbox=True
            )
            b2 = await handle_coach_message(
                session, user_id=user_id, text="今天还能吃多少", is_sandbox=True
            )
            assert b1.intent == "budget_query" and b1.card_type == "budget"
            assert b2.intent == "budget_query" and b2.card_type == "budget"

        # 2. 文本「今天吃了一碗牛肉面」-> 粗记预览卡片 -> 点击确认入账，恰好写入 1 条 rough diet_log
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
        rough_reply = await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=txt_msg_id,
            text="今天吃了一碗牛肉面",
        )
        assert rough_reply is not None
        assert rough_reply.intent == "diet_rough"
        assert rough_reply.card_type == "diet_preview"
        assert rough_reply.card_payload["logging_precision"] == "rough"

        preview_card_id = adapter.sent_cards[0][1]
        card_ids_to_clean.append(preview_card_id)
        confirm_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=preview_card_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert confirm_card is not None and "已入账" in confirm_card.markdown_body

        async with AsyncSessionLocal() as session:
            logs1 = list(
                (await session.execute(select(DietLog).where(DietLog.user_id == user_id)))
                .scalars()
                .all()
            )
            assert len(logs1) == 1
            assert logs1[0].logging_precision == "rough"

        # 3. 语音转写「午饭吃了黄焖鸡」-> 同样走粗记预览并可确认入账
        monkeypatch.setattr(settings, "asr_api_key", SecretStr("sk-asr-test"))
        monkeypatch.setattr(settings, "asr_base_url", "https://api.openai.com/v1")
        voice_adapter = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=True,
            transcript="午饭吃了黄焖鸡",
        )
        voice_reply = await voice_adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=aud_msg_id,
            text="",
            audio_file_key="file_v3_lunch",
            audio_duration_ms=4000,
        )
        assert voice_reply is not None
        assert voice_reply.intent == "diet_rough"
        assert voice_reply.card_type == "diet_preview"
        assert voice_reply.card_payload["meal_type"] == "lunch"
        assert "我听到的是：午饭吃了黄焖鸡" in voice_adapter.updated_cards[-1][1].markdown_body

        voice_card_id = voice_adapter.sent_cards[0][1]
        card_ids_to_clean.append(voice_card_id)
        v_confirm = await voice_adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=voice_card_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert v_confirm is not None and "已入账" in v_confirm.markdown_body

        async with AsyncSessionLocal() as session:
            logs2 = list(
                (await session.execute(select(DietLog).where(DietLog.user_id == user_id)))
                .scalars()
                .all()
            )
            assert len(logs2) == 2
    finally:
        for cid in card_ids_to_clean:
            extra_keys.append(f"feishu_diet_preview:{cid}")
            extra_keys.append(f"feishu_card_action:{cid}")
        await _cleanup_m3c_user(user_id, extra_idem_keys=extra_keys)


# =============================================================================
# 5. 第 1 轮小修回归：改期排除 now+15min 之前时段 & 「重新同步日历」恢复 freebusy
# =============================================================================


async def test_m3c_rework_reschedule_excludes_past_slots_before_now_plus_15min() -> None:
    mon = date(2026, 5, 4)
    # 提交时间为当地 10:00 CST（UTC 02:00）；12:00-22:00 全部被占满，只剩上午空闲
    now_1000_cst_utc = datetime(2026, 5, 4, 2, 0, tzinfo=UTC)
    busy = [_local_interval(mon, "Asia/Shanghai", (12, 0), (22, 0))]

    sug = find_reschedule_candidates(
        local_date=mon,
        tz_name="Asia/Shanghai",
        planned_time="19:00",
        session_minutes=60,
        busy_intervals=busy,
        now_utc=now_1000_cst_utc,
    )
    assert sug is not None
    # 所有候选必须 >= 10:15（08:00、09:30、10:00 全部被过滤，仅剩 11:00 与 10:30）
    assert sug.candidates == ("11:00", "10:30")
    for hhmm in sug.candidates:
        h, m = (int(p) for p in hhmm.split(":"))
        assert (h, m) >= (10, 15)

    # 端到端通过晨间问候提交（10:00 CST）：确认准备度卡也不会给出 < 10:15 的候选
    suffix = uuid4().hex[:8]
    open_id = f"ou_past_{suffix}"
    user_id = f"feishu_{open_id}"
    card_id = f"om_past_{suffix}"
    idem_keys = [
        f"feishu_morning_checkin:{card_id}",
        f"feishu_reschedule_candidates:{card_id}",
    ]
    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai", preferred_time="19:00")
        cal_client = _FakeCalendarClient(busy_intervals=busy)
        cal_proj = CalendarProjector(cal_client, clock=lambda: now_1000_cst_utc)
        adapter = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=False,
            calendar_projector=cal_proj,
        )
        card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_id,
            action_id="morning_checkin_submit",
            value={"action_id": "morning_checkin_submit", "local_date": mon.isoformat()},
            form_value={
                "sleep_bucket": "7-8",
                "subjective_energy": "4",
                "discomfort": ["none"],
            },
        )
        assert card is not None
        resched_labels = [a.label for a in card.actions if a.action_id == "reschedule_today"]
        assert resched_labels == ["改到 11:00", "改到 10:30"]
    finally:
        await _cleanup_m3c_user(user_id, extra_idem_keys=idem_keys)


async def test_m3c_rework_resync_calendar_clears_freebusy_unavailable() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_fbrec_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)
    msg_id = f"om_resync_{suffix}"
    idem_keys = [f"feishu_msg:{msg_id}"]
    now_0800_cst_utc = datetime(2026, 5, 4, 0, 0, tzinfo=UTC)

    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai", preferred_time="19:00")
        busy = [_local_interval(mon, "Asia/Shanghai", (18, 30), (20, 0))]
        cal_client = _FakeCalendarClient(busy_intervals=busy, freebusy_unavailable=True)
        cal_proj = CalendarProjector(cal_client, clock=lambda: now_0800_cst_utc)

        # 1. 首次查询遇权限错误 -> 标记 freebusy 不可用并静默返回 None
        async with AsyncSessionLocal() as session:
            assert await cal_proj.suggest_reschedule_for_day(session, user_id, mon) is None
            assert await is_capability_unavailable(session, user_id, "freebusy") is True

        # 2. 用户发送「重新同步日历」-> 同步清除 calendar 与 freebusy 不可用标记
        adapter = _FakeFeishuAdapter(
            owner_open_id=open_id,
            is_sandbox=False,
            calendar_projector=cal_proj,
        )
        resync_reply = await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=msg_id,
            text="重新同步日历",
        )
        assert resync_reply is not None
        async with AsyncSessionLocal() as session:
            assert await is_capability_unavailable(session, user_id, "calendar") is False
            assert await is_capability_unavailable(session, user_id, "freebusy") is False

        # 3. 开通权限后再次查询 -> 正常返回改期候选
        cal_client.freebusy_unavailable = False
        async with AsyncSessionLocal() as session:
            recovered = await cal_proj.suggest_reschedule_for_day(session, user_id, mon)
            assert recovered is not None
            assert recovered.candidates == ("20:00", "17:30")
    finally:
        await _cleanup_m3c_user(user_id, extra_idem_keys=idem_keys)
