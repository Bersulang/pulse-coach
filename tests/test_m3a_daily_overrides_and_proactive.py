import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select

from app.agent.orchestrator import handle_coach_message
from app.channels.base import CoachCard
from app.channels.feishu import (
    FeishuChannelAdapter,
    build_coach_reply_card,
    build_proactive_card,
    render_feishu_card,
)
from app.channels.feishu_daily import (
    SLEEP_BUCKET_HOURS,
    parse_evening_rpe_form,
    parse_morning_checkin_form,
)
from app.core.config import settings
from app.core.daily_adapt import run_daily_adapt_service
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    DailySessionOverride,
    EventIdempotencyLog,
    User,
    WorkoutLog,
)
from app.core.proactive import (
    MAX_DAILY_PROACTIVE_MESSAGES,
    dispatch_evening_check,
    dispatch_morning_checkin,
    register_proactive_handlers,
)
from app.core.repository import (
    ensure_user,
    get_effective_day,
    insert_diet_log,
    save_idempotent_response,
    upsert_biometric_log,
    upsert_feishu_workbook,
    upsert_user_profile,
    upsert_workout_log,
)
from app.projections.bitable_client import (
    BitableAppInfo,
    BitableFieldSpec,
    BitableRecord,
    BitableViewSpec,
)
from app.projections.calendar import CalendarProjector
from app.projections.calendar_client import CalendarEventInput
from app.projections.outbox import OutboxWorker, compute_next_daily_trigger_utc
from app.projections.pin import PinProjector
from app.projections.workbook import WorkbookProjector, date_to_bitable_ms
from app.schemas.diet import MealFoodEstimate
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.schemas.telemetry import BiometricInput
from app.tools.metabolism import build_goal_policy


async def _cleanup_m3a_user(user_id: str, extra_idem_keys: list[str] | None = None) -> None:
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


def _sample_profile(tz: str = "Asia/Shanghai") -> UserProfile:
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
        preferred_training_time="19:00",
        session_minutes=60,
        parq_confirmed=True,
        medical_red_flags=[],
    )


def _sample_workout_plan(weekdays: tuple[int, ...] = (1, 3, 5), sets: int = 4) -> WorkoutPlan:
    return WorkoutPlan(
        summary="三分化减脂抗阻计划",
        weekly_schedule=[
            DailyWorkout(
                day_index=d,
                focus=f"训练日{d}",
                exercises=[
                    ExerciseItem(
                        exercise_id="barbell_bench_press",
                        name="杠铃卧推",
                        target_muscles=["chest", "triceps"],
                        sets=sets,
                        reps_min=8,
                        reps_max=10,
                        rest_seconds=90,
                    ),
                    ExerciseItem(
                        exercise_id="dumbbell_row",
                        name="哑铃划船",
                        target_muscles=["back", "biceps"],
                        sets=sets,
                        reps_min=10,
                        reps_max=12,
                        rest_seconds=60,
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
    weekdays: tuple[int, ...] = (1, 3, 5),
    sets: int = 4,
    is_sandbox: bool = False,
) -> str:
    profile = _sample_profile(tz=tz)
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(weekdays=weekdays, sets=sets)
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


class _FakeBitableClient:
    def __init__(self) -> None:
        self._seq = 0
        self.records: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    async def create_app(self, name: str, *, time_zone: str = "Asia/Shanghai") -> BitableAppInfo:
        self._seq += 1
        token = f"bascn_m3a_{self._seq}"
        return BitableAppInfo(app_token=token, url=f"https://feishu.cn/base/{token}")

    async def create_table(
        self, app_token: str, table_name: str, fields: list[BitableFieldSpec]
    ) -> str:
        self._seq += 1
        tid = f"tbl_m3a_{self._seq}"
        self.records[(app_token, tid)] = {}
        return tid

    async def create_view(self, app_token: str, table_id: str, spec: BitableViewSpec) -> str:
        self._seq += 1
        return f"vew_m3a_{self._seq}"

    async def add_collaborator(
        self, app_token: str, open_id: str, *, perm: str = "full_access"
    ) -> None:
        return None

    async def batch_create_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> list[str]:
        bucket = self.records.setdefault((app_token, table_id), {})
        ids: list[str] = []
        for fields in records:
            self._seq += 1
            rid = f"rec_m3a_{self._seq}"
            bucket[rid] = dict(fields)
            ids.append(rid)
        return ids

    async def batch_update_records(
        self,
        app_token: str,
        table_id: str,
        records: list[BitableRecord],
    ) -> None:
        bucket = self.records.setdefault((app_token, table_id), {})
        for rec in records:
            bucket.setdefault(rec.record_id, {}).update(rec.fields)

    async def batch_delete_records(
        self,
        app_token: str,
        table_id: str,
        record_ids: list[str],
    ) -> None:
        bucket = self.records.setdefault((app_token, table_id), {})
        for rid in record_ids:
            bucket.pop(rid, None)

    async def list_records(self, app_token: str, table_id: str) -> list[BitableRecord]:
        bucket = self.records.get((app_token, table_id), {})
        return [BitableRecord(record_id=rid, fields=dict(f)) for rid, f in bucket.items()]


class _FakeCalendarClient:
    def __init__(self) -> None:
        self._seq = 0
        self.events: dict[tuple[str, str], CalendarEventInput] = {}

    async def create_calendar(self, summary: str, *, description: str = "") -> str:
        self._seq += 1
        return f"cal_m3a_{self._seq}"

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str,
    ) -> str:
        self._seq += 1
        eid = f"evt_m3a_{self._seq}"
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


class _FakePinClient:
    def __init__(self) -> None:
        self._seq = 0
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.pinned: list[str] = []

    async def send_card(self, open_id: str, card: CoachCard) -> str | None:
        self._seq += 1
        mid = f"om_pin_{self._seq}"
        self.sent_cards.append((open_id, mid, card))
        return mid

    async def pin_message(self, message_id: str) -> None:
        self.pinned.append(message_id)

    async def unpin_message(self, message_id: str) -> None:
        return None


class _FakeFeishuAdapter(FeishuChannelAdapter):
    def __init__(self, *, owner_open_id: str = "", is_sandbox: bool = False) -> None:
        self.app_id = "cli_m3a_fake"
        self._app_secret = "secret_m3a_fake"
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self._seq = 0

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


# =============================================================================
# 1. 模板污染隔离：周一黄灯降载不影响下周一，连续两周不叠乘，投影与菜单读生效课表
# =============================================================================


async def test_m3a_template_isolation_no_compounding_and_projections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_iso_{suffix}"
    user_id = f"feishu_{open_id}"
    mon1 = date(2026, 5, 4)  # 周一
    mon2 = date(2026, 5, 11)  # 下周一

    try:
        plan_id = await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)

        # 预置 8 天穿戴基线以触发 Level A 黄灯降载
        async with AsyncSessionLocal() as session:
            for offset in range(1, 9):
                await upsert_biometric_log(
                    session,
                    user_id=user_id,
                    local_date=mon1 - timedelta(days=offset),
                    data=BiometricInput(source="apple_watch", hrv=60.0, rhr=58, sleep_hours=7.5),
                    readiness_score=85,
                )
            await session.commit()

        # 周一 2026-05-04 触发黄灯降载
        async with AsyncSessionLocal() as session:
            res1 = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="apple_watch",
                    local_date=mon1,
                    hrv=48.0,
                    rhr=64,
                    sleep_hours=6.0,
                ),
            )
            assert res1.readiness is not None and res1.readiness.zone == "yellow"
            assert res1.plan_adjusted is True
            assert res1.plan_version == 1
            assert res1.adjusted_day is not None
            assert res1.adjusted_day.exercises[0].sets == 3

        # 校验：周模板原封不动（4 组，plan_version=1）；mon1=3 组；下周一 mon2=4 组
        async with AsyncSessionLocal() as session:
            plan_row = (
                await session.execute(select(ActivePlan).where(ActivePlan.id == plan_id))
            ).scalar_one()
            assert plan_row.plan_version == 1
            assert plan_row.workout_plan["weekly_schedule"][0]["exercises"][0]["sets"] == 4

            eff_mon1 = await get_effective_day(session, user_id, mon1)
            eff_mon2 = await get_effective_day(session, user_id, mon2)
            assert eff_mon1 is not None and eff_mon1.exercises[0].sets == 3
            assert eff_mon2 is not None and eff_mon2.exercises[0].sets == 4

        # 同步 Bitable、Calendar 与 Weekly Pin（起点 mon1）
        bitable = _FakeBitableClient()
        wb_projector = WorkbookProjector(bitable)
        cal_client = _FakeCalendarClient()
        cal_projector = CalendarProjector(cal_client)
        pin_client = _FakePinClient()
        pin_projector = PinProjector(pin_client)

        async with AsyncSessionLocal() as session:
            await wb_projector.sync_plan(session, user_id, today_override=mon1)
            await cal_projector.sync_plan(session, user_id, today_override=mon1)
            await pin_projector.refresh_weekly_pin(session, user_id, today_override=mon1)
            await session.commit()

        # 校验 Bitable 中 mon1 动作是 3×8-10 且标注「黄灯降载」，mon2 保持 4×8-10 且无调整原因
        workout_table_rows: list[dict[str, Any]] = []
        for (_app, _tid), rec_map in bitable.records.items():
            for fields in rec_map.values():
                if fields.get("动作") == "杠铃卧推":
                    workout_table_rows.append(fields)
        by_date_ms = {r["日期"]: r for r in workout_table_rows}
        assert len(by_date_ms) == 6
        mon1_row = by_date_ms[date_to_bitable_ms(mon1, "Asia/Shanghai")]
        mon2_row = by_date_ms[date_to_bitable_ms(mon2, "Asia/Shanghai")]
        assert mon1_row["目标组数×次数"] == "3×8-10"
        assert mon1_row["调整原因"] == "黄灯降载"
        assert mon2_row["目标组数×次数"] == "4×8-10"
        assert mon2_row["调整原因"] == ""

        # 校验 Calendar 中 mon1 日程是 3 组，mon2 日程保持 4 组
        mon_events = sorted(
            [ev for ev in cal_client.events.values() if "训练日1" in ev.summary],
            key=lambda e: e.start_timestamp,
        )
        assert len(mon_events) == 2
        assert "3 组 × 8-10 次" in mon_events[0].description
        assert "4 组 × 8-10 次" in mon_events[1].description

        # 校验 Pin 本周课表卡片与自定义菜单「今日课表」均读取 mon1 生效课表（3 组而非 4 组）
        assert len(pin_client.sent_cards) == 1
        assert "训练日1" in pin_client.sent_cards[0][2].markdown_body

        monkeypatch.setattr("app.channels.feishu.resolve_local_date", lambda tz, ov=None: mon1)
        menu_adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        today_card = await menu_adapter.handle_bot_menu_async(open_id, "menu_today_plan")
        assert today_card is not None
        assert "3 组" in today_card.markdown_body
        assert "4 组" not in today_card.markdown_body

        # 下周一 mon2 再次触发黄灯降载：应依然从周模板 4 组降为 3 组，严禁叠乘为 2 组
        async with AsyncSessionLocal() as session:
            res2 = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="apple_watch",
                    local_date=mon2,
                    hrv=48.0,
                    rhr=64,
                    sleep_hours=6.0,
                ),
            )
            assert res2.readiness is not None and res2.readiness.zone == "yellow"
            assert res2.adjusted_day is not None
            assert res2.adjusted_day.exercises[0].sets == 3
    finally:
        await _cleanup_m3a_user(user_id)


# =============================================================================
# 2. 准备度按钮真实语义：黄/红按钮差异、改选最后生效、已练完拒绝、Outbox 投影入队
# =============================================================================


async def test_m3a_readiness_buttons_yellow_red_rechoose_completed_and_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_rbtn_{suffix}"
    user_id = f"feishu_{open_id}"
    target_date = date(2026, 5, 4)  # 周一
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)
    monkeypatch.setattr(settings, "feishu_pin_enabled", True)

    adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
    msg_ids = [f"om_rbtn_{i}_{suffix}" for i in range(1, 5)]
    idem_keys = [f"feishu_card_action:{m}" for m in msg_ids]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)
        async with AsyncSessionLocal() as session:
            await upsert_feishu_workbook(
                session,
                user_id=user_id,
                app_token=f"bascn_rbtn_{suffix}",
                url=f"https://feishu.cn/base/bascn_rbtn_{suffix}",
                table_ids={"workout": "tbl_w"},
            )
            await session.commit()

        # 1. 黄灯卡有 3 个按钮；红灯卡只有 2 个按钮（严禁出现「照常练」）
        from app.agent.orchestrator import CoachReply

        y_card = render_feishu_card(
            build_coach_reply_card(
                CoachReply(
                    intent="telemetry",
                    text="黄灯降载",
                    card_type="readiness",
                    card_payload={
                        "local_date": target_date.isoformat(),
                        "readiness": {"score": 60, "zone": "yellow", "level": "B"},
                    },
                )
            )
        )
        y_btns = [e["text"]["content"] for e in y_card["body"]["elements"] if e["tag"] == "button"]
        assert y_btns == ["照常练", "接受降载", "改主动恢复"]

        r_card = render_feishu_card(
            build_coach_reply_card(
                CoachReply(
                    intent="telemetry",
                    text="红灯恢复",
                    card_type="readiness",
                    card_payload={
                        "local_date": target_date.isoformat(),
                        "readiness": {"score": 35, "zone": "red", "level": "B"},
                    },
                )
            )
        )
        r_btns = [e["text"]["content"] for e in r_card["body"]["elements"] if e["tag"] == "button"]
        assert r_btns == ["改主动恢复", "接受降载"]
        assert "照常练" not in r_btns

        # 2. 卡片 1 点「接受降载」-> 写 deload 覆盖、含训练本链接、入队 workbook+calendar（无 pin）
        c1 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_ids[0],
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": target_date.isoformat()},
        )
        assert c1 is not None
        assert "已选择：接受降载" in c1.markdown_body
        assert "3 组" in c1.markdown_body
        assert len(c1.actions) == 1 and c1.actions[0].label == "打开训练本"
        assert c1.actions[0].url == f"https://feishu.cn/base/bascn_rbtn_{suffix}"

        async with AsyncSessionLocal() as session:
            eff1 = await get_effective_day(session, user_id, target_date)
            assert eff1 is not None and eff1.exercises[0].sets == 3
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
            assert "calendar_sync_plan" in job_types
            assert "pin_refresh" not in job_types

        # 3. 同日新卡片 2 改选「照常练」-> 最后一次生效，恢复原 4 组
        c2 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_ids[1],
            action_id="readiness_keep_plan",
            value={"action_id": "readiness_keep_plan", "local_date": target_date.isoformat()},
        )
        assert c2 is not None and "已选择：照常练" in c2.markdown_body
        async with AsyncSessionLocal() as session:
            eff2 = await get_effective_day(session, user_id, target_date)
            assert eff2 is not None and eff2.exercises[0].sets == 4

        # 4. 同日新卡片 3 改选「改主动恢复」-> 覆盖为红灯主动恢复
        c3 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_ids[2],
            action_id="readiness_active_recovery",
            value={"action_id": "readiness_active_recovery", "local_date": target_date.isoformat()},
        )
        assert c3 is not None and "已选择：改主动恢复" in c3.markdown_body
        async with AsyncSessionLocal() as session:
            eff3 = await get_effective_day(session, user_id, target_date)
            assert eff3 is not None and "主动恢复" in eff3.focus

        # 5. 当日已完成训练后，新卡片 4 点击降载 -> 拒绝调整并提示「今天已完成训练，不再调整」
        async with AsyncSessionLocal() as session:
            plan = (
                await session.execute(select(ActivePlan).where(ActivePlan.user_id == user_id))
            ).scalar_one()
            await upsert_workout_log(
                session,
                user_id=user_id,
                plan_id=plan.id,
                day_index=target_date.isoweekday(),
                local_date=target_date,
                status="completed",
                rpe_score=7,
                sets_detail=[],
            )
            await session.commit()

        c4 = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_ids[3],
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": target_date.isoformat()},
        )
        assert c4 is not None
        assert "今天已完成训练，不再调整" in c4.markdown_body
        assert c4.actions == []
        async with AsyncSessionLocal() as session:
            ovr = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == target_date,
                    )
                )
            ).scalar_one()
            assert ovr.mode == "active_recovery"  # 未被第 4 次点击改写
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 3. 晨间主动问候：解析多形态单测、触发门槛、提交评估及同卡再点准备度按钮、安全红旗拦截
# =============================================================================


async def test_m3a_morning_checkin_parser_submit_safety_and_triggers() -> None:
    # A. 表单纯解析多形态测试
    for bucket, expected_hours in SLEEP_BUCKET_HOURS.items():
        bio, errs = parse_morning_checkin_form(
            {
                "sleep_bucket": [bucket],
                "subjective_energy": {"value": "4"},
                "discomfort": '["knee", "none"]',
                "notes": "昨晚轻微落枕",
            }
        )
        assert errs == [] and bio is not None
        assert bio.source == "manual_checkin"
        assert bio.sleep_hours == expected_hours
        assert bio.subjective_energy == 4
        assert "膝盖不适" in bio.complaint_text
        assert "无明显不适" not in bio.complaint_text

    bad_bio, bad_errs = parse_morning_checkin_form(
        {"sleep_bucket": "", "subjective_energy": "9", "notes": "x" * 201}
    )
    assert bad_bio is None and len(bad_errs) == 3

    suffix = uuid4().hex[:8]
    open_id = f"ou_morn_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 训练日
    tue = date(2026, 5, 5)  # 休息日
    card_submit_id = f"om_morn_sub_{suffix}"
    card_safety_id = f"om_morn_safe_{suffix}"
    idem_keys = [
        f"feishu_morning_checkin:{card_submit_id}",
        f"feishu_card_action:{card_submit_id}",
        f"feishu_morning_checkin:{card_safety_id}",
    ]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)

        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def _fake_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            sent.append((uid, etype, msg, payload))
            return f"om_sent_{len(sent)}"

        # B. 触发门槛：静默期跳过、休息日跳过、训练日无体征触发、已有体征跳过、达每日 3 条上限跳过
        async with AsyncSessionLocal() as session:
            # 1) 静默期（上海 06:00 = UTC 前一日 22:00）
            q_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 3, 22, 0, tzinfo=UTC),
                notify_fn=_fake_notify,
            )
            assert q_evt is not None and q_evt.sent is False and q_evt.reason == "quiet_hours"

            # 2) 周二休息日 07:35 CST（UTC 5/4 23:35）-> 返回 None 不发送
            rest_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 23, 35, tzinfo=UTC),
                notify_fn=_fake_notify,
            )
            assert rest_evt is None

            # 3) 周一训练日 07:35 CST（UTC 5/3 23:35）无体征 -> 发出晨间问候卡
            ok_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 3, 23, 35, tzinfo=UTC),
                notify_fn=_fake_notify,
            )
            await session.commit()
            assert (
                ok_evt is not None
                and ok_evt.sent is True
                and ok_evt.event_type == "morning_checkin"
            )
            assert len(sent) == 1
            rendered = render_feishu_card(
                build_proactive_card(ok_evt.event_type, ok_evt.message, payload=sent[0][3])
            )
            assert any(el.get("tag") == "form" for el in rendered["body"]["elements"])

        # 4) 模拟今日已达 3 条上限（换周三 2026-05-06 测试）-> 返回 daily_cap_reached
        wed = date(2026, 5, 6)
        async with AsyncSessionLocal() as session:
            for idx in range(MAX_DAILY_PROACTIVE_MESSAGES):
                await save_idempotent_response(
                    session,
                    idempotency_key=f"proactive:{user_id}:{wed.isoformat()}:dummy_{idx}",
                    event_type="proactive_dummy",
                    snapshot={},
                )
            cap_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 5, 23, 35, tzinfo=UTC),  # 周三 07:35 CST
                notify_fn=_fake_notify,
            )
            await session.commit()
            assert cap_evt is not None and cap_evt.sent is False
            assert cap_evt.reason == "daily_cap_reached"

        # C. 提交晨间表单 -> 落库体征 + 产出准备度卡 -> 在同一张已 Patch 卡片上再点按钮成功
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        res_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_submit_id,
            action_id="morning_checkin_submit",
            value={"action_id": "morning_checkin_submit", "local_date": mon.isoformat()},
            form_value={
                "sleep_bucket": "5-6",
                "subjective_energy": "2",
                "discomfort": ["none"],
                "notes": "昨晚稍微晚睡了一点",
            },
        )
        assert res_card is not None
        assert res_card.theme in ("orange", "red")
        assert len(res_card.actions) >= 2

        # 同一张卡片提交后已有体征，再次检查当日晨间问候应跳过（因今日已有体征日志）
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(EventIdempotencyLog).where(
                    EventIdempotencyLog.idempotency_key
                    == f"proactive:{user_id}:{mon.isoformat()}:morning_checkin"
                )
            )
            await session.commit()
            skip_has_bio = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 0, 10, tzinfo=UTC),
                notify_fn=_fake_notify,
            )
            assert skip_has_bio is None

        # 在同一张被 Patch 成准备度卡的 card_submit_id 上点击「接受降载」不受表单幂等键阻塞
        btn_after_checkin = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_submit_id,
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": mon.isoformat()},
        )
        assert btn_after_checkin is not None
        assert "已选择：接受降载" in btn_after_checkin.markdown_body

        # D. 备注含医疗安全红旗 -> Patch 红色医疗安全提示卡
        safe_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_safety_id,
            action_id="morning_checkin_submit",
            value={"action_id": "morning_checkin_submit", "local_date": tue.isoformat()},
            form_value={
                "sleep_bucket": "6-7",
                "subjective_energy": "3",
                "discomfort": ["none"],
                "notes": "今早胸痛呼吸困难有点头晕",
            },
        )
        assert safe_card is not None
        assert safe_card.theme == "red"
        assert "医疗安全" in safe_card.title
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 4. 晚间卡片：无内容不发、有内容合并一卡、「练完了」与「今天没练」落库及幂等
# =============================================================================


async def test_m3a_evening_card_merge_skip_empty_done_skipped_and_idempotency() -> None:
    rpe_ok, rpe_errs = parse_evening_rpe_form({"rpe_score": ["8"]})
    assert rpe_ok == 8 and rpe_errs == []
    rpe_bad, bad_errs = parse_evening_rpe_form({"rpe_score": "15"})
    assert rpe_bad is None and len(bad_errs) == 1

    suffix = uuid4().hex[:8]
    open_id = f"ou_eve_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 训练日
    wed = date(2026, 5, 6)  # 训练日
    done_msg_id = f"om_eve_done_{suffix}"
    skip_msg_id = f"om_eve_skip_{suffix}"
    idem_keys = [
        f"feishu_card_action:{done_msg_id}",
        f"feishu_card_action:{skip_msg_id}",
    ]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)
        sent: list[tuple[str, str, str, dict[str, Any]]] = []

        async def _fake_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            sent.append((uid, etype, msg, payload))
            return f"om_eve_sent_{len(sent)}"

        # 1. 周二休息日且无饮食日志 -> 不发空卡
        async with AsyncSessionLocal() as session:
            empty_evt = await dispatch_evening_check(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 5, 13, 5, tzinfo=UTC),  # 21:05 CST
                notify_fn=_fake_notify,
            )
            assert empty_evt is None
            assert len(sent) == 0

        # 2. 周一训练日未打卡 + 有饮食日志 -> 合并为 1 张晚间卡片
        async with AsyncSessionLocal() as session:
            await insert_diet_log(
                session,
                user_id=user_id,
                local_date=mon,
                meal_type="lunch",
                logging_precision="fine",
                calories=750.0,
                protein_g=48.0,
                carbs_g=85.0,
                fat_g=22.0,
                items=[
                    MealFoodEstimate(
                        food_id="chicken_breast",
                        name="鸡胸肉套餐",
                        grams=300.0,
                        calories=750.0,
                        protein_g=48.0,
                        carbs_g=85.0,
                        fat_g=22.0,
                        confidence="high",
                    )
                ],
                client_request_id=f"eve_diet_{suffix}",
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            merged_evt = await dispatch_evening_check(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 13, 5, tzinfo=UTC),  # 21:05 CST
                notify_fn=_fake_notify,
            )
            await session.commit()
            assert merged_evt is not None and merged_evt.sent is True
            assert len(sent) == 1
            payload = sent[0][3]
            assert payload["need_workout_checkin"] is True
            assert payload["diet_summary"] and "750" in payload["diet_summary"]
            rendered = render_feishu_card(
                build_proactive_card("evening_check", merged_evt.message, payload=payload)
            )
            tags = [el.get("tag") for el in rendered["body"]["elements"]]
            assert "form" in tags and "button" in tags  # 表单「练完了」+ 独立按钮「今天没练」

        # 3. 点击「练完了」写入 completed + rpe_score=8，重复点击幂等
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        done_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=done_msg_id,
            action_id="evening_workout_done",
            value={"action_id": "evening_workout_done", "local_date": mon.isoformat()},
            form_value={"rpe_score": "8"},
        )
        assert done_card is not None and done_card.theme == "green"
        assert "RPE 8" in done_card.markdown_body

        dup_done = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=done_msg_id,
            action_id="evening_workout_done",
            value={"action_id": "evening_workout_done", "local_date": mon.isoformat()},
            form_value={"rpe_score": "8"},
        )
        assert dup_done is None

        # 4. 周三点击「今天没练」写入 status='skipped', rpe_score=None，重复点击幂等
        skip_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=skip_msg_id,
            action_id="evening_workout_skipped",
            value={"action_id": "evening_workout_skipped", "local_date": wed.isoformat()},
        )
        assert skip_card is not None and skip_card.actions == []
        assert "没关系" in skip_card.markdown_body

        dup_skip = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=skip_msg_id,
            action_id="evening_workout_skipped",
            value={"action_id": "evening_workout_skipped", "local_date": wed.isoformat()},
        )
        assert dup_skip is None

        async with AsyncSessionLocal() as session:
            wlogs = list(
                (
                    await session.execute(
                        select(WorkoutLog)
                        .where(WorkoutLog.user_id == user_id)
                        .order_by(WorkoutLog.local_date.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert len(wlogs) == 2
            assert wlogs[0].local_date == mon
            assert wlogs[0].status == "completed" and wlogs[0].rpe_score == 8
            assert wlogs[1].local_date == wed
            assert wlogs[1].status == "skipped" and wlogs[1].rpe_score is None
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 5. 发送失败不写冷却键、Outbox 与 /cron/heartbeat 共享冷却键不重发、多时区触发点计算
# =============================================================================


async def test_m3a_send_failure_no_cooldown_shared_outbox_cron_and_multi_tz(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. 多时区主动触发点（07:30 / 12:00 / 21:00）精确计算
    cache = {
        "feishu_sh": ("Asia/Shanghai", True, False),
        "feishu_la": ("America/Los_Angeles", True, False),
    }
    # 2026-05-03 23:00Z -> 上海 07:00 CST（下一点 07:30 CST=23:30Z），LA 16:00 PDT
    t1 = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 5, 3, 23, 0, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t1 == datetime(2026, 5, 3, 23, 30, tzinfo=UTC)

    # 2026-05-04 03:00Z -> 上海 11:00 CST（12:00 CST=04:00Z），LA 20:00 PDT（21:00 PDT=04:00Z）
    t2 = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 5, 4, 3, 0, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t2 == datetime(2026, 5, 4, 4, 0, tzinfo=UTC)

    # 2026-05-04 12:30Z -> 上海 20:30 CST（21:00 CST=13:00Z），LA 05:30 PDT（07:30 PDT=14:30Z）
    t3 = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 5, 4, 12, 30, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t3 == datetime(2026, 5, 4, 13, 0, tzinfo=UTC)

    # B. 发送失败不写冷却键 + Outbox 重试补发成功 + /api/v1/cron/heartbeat 共享冷却键不重发
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_pro_{suffix}"
    cron_secret = f"cron_m3a_{suffix}"
    monkeypatch.setattr(settings, "cron_secret", SecretStr(cron_secret))
    mon_0735_utc = datetime(2026, 5, 3, 23, 35, tzinfo=UTC)  # 周一 07:35 CST

    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai", weekdays=(1, 3, 5))

        fail_first = True
        delivered: list[tuple[str, str]] = []

        async def _flaky_notify(
            uid: str, etype: str, msg: str, payload: dict[str, Any]
        ) -> str | None:
            nonlocal fail_first
            if fail_first:
                fail_first = False
                return None  # 模拟发送失败
            delivered.append((uid, etype))
            return f"om_ok_{len(delivered)}"

        worker = OutboxWorker(
            base_backoff_seconds=5,
            enable_daily_scheduler=True,
            clock=lambda: mon_0735_utc,
        )
        register_proactive_handlers(worker, notify_fn=_flaky_notify)

        # 1. 到达 07:35 CST -> 入队 proactive_morning_checkin
        enq = await worker.enqueue_daily_workbook_jobs(now_utc=mon_0735_utc)
        assert enq >= 1

        # 2. 首次执行发送返回 None -> Outbox 退避重试，且冷却键绝不落库
        t0 = datetime.now(UTC) + timedelta(seconds=1)
        assert await worker.process_one(now=t0) is True
        assert delivered == []
        async with AsyncSessionLocal() as session:
            cd_after_fail = await session.get(
                EventIdempotencyLog,
                f"proactive:{user_id}:2026-05-04:morning_checkin",
            )
            assert cd_after_fail is None

        # 3. 退避到期后重试 -> 发送成功并写入冷却键
        assert await worker.process_one(now=t0 + timedelta(seconds=10)) is True
        assert delivered == [(user_id, "morning_checkin")]
        async with AsyncSessionLocal() as session:
            cd_after_ok = await session.get(
                EventIdempotencyLog,
                f"proactive:{user_id}:2026-05-04:morning_checkin",
            )
            assert cd_after_ok is not None

        # 4. 随后调用 /api/v1/cron/heartbeat（09:00 CST）-> 命中共享冷却键，不重发 morning_checkin
        hb_resp = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={
                "now_utc": "2026-05-04T01:00:00Z",
                "user_ids": [user_id],
            },
            headers={"X-Cron-Secret": cron_secret},
        )
        assert hb_resp.status_code == 200
        hb_data = hb_resp.json()
        morning_events = [e for e in hb_data["events"] if e["event_type"] == "morning_checkin"]
        assert len(morning_events) == 1
        assert morning_events[0]["sent"] is False
        assert morning_events[0]["reason"] == "cooldown"
    finally:
        await _cleanup_m3a_user(user_id)


# =============================================================================
# 6. 第 1 轮返工回归：红灯旧卡「照常练」拦截、转绿撤销自动降载/保留手选、并发防重发
# =============================================================================


async def test_m3a_rework_red_zone_rejects_old_yellow_card_keep_plan() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_redblk_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 周一
    wed = date(2026, 5, 6)  # 周三（测安全熔断分支）
    old_yellow_card_id = f"om_old_yellow_{suffix}"
    safety_old_card_id = f"om_old_safe_{suffix}"
    idem_keys = [
        f"feishu_card_action:{old_yellow_card_id}",
        f"feishu_card_action:{safety_old_card_id}",
    ]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)

        # 1. 早上评估为黄灯 -> 写入 deload 覆盖
        async with AsyncSessionLocal() as session:
            y_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=mon,
                    sleep_hours=6.0,
                    subjective_sleep_score=3,
                    subjective_energy=2,
                ),
            )
            assert y_res.readiness is not None and y_res.readiness.zone == "yellow"

        # 2. 随后反馈剧烈酸痛/没睡好 -> 重评为红灯并置换为 active_recovery
        async with AsyncSessionLocal() as session:
            r_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="nlp_inferred",
                    local_date=mon,
                    sleep_hours=4.0,
                    subjective_sleep_score=1,
                    subjective_energy=1,
                    doms={"chest": 5},
                ),
            )
            assert r_res.readiness is not None and r_res.readiness.zone == "red"
            assert r_res.plan_adjusted is True

        # 3. 用户点击早上那张旧黄灯卡片的「照常练」-> 服务端拒绝，卡片换为红灯提示 + 双按钮
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        rejected_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=old_yellow_card_id,
            action_id="readiness_keep_plan",
            value={"action_id": "readiness_keep_plan", "local_date": mon.isoformat()},
        )
        assert rejected_card is not None
        assert rejected_card.theme == "red"
        assert (
            "今天恢复度为红灯，为安全起见不支持照常练，可以选择改主动恢复或接受降载"
            in rejected_card.markdown_body
        )
        assert [a.label for a in rejected_card.actions] == ["改主动恢复", "接受降载"]

        # 校验数据库覆盖仍保持 active_recovery，未被篡改回 keep
        async with AsyncSessionLocal() as session:
            ovr = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == mon,
                    )
                )
            ).scalar_one()
            assert ovr.mode == "active_recovery"

        # 在被 Patch 后的卡片上点击「接受降载」仍可正常生效（未误消耗 action_key）
        deload_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=old_yellow_card_id,
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": mon.isoformat()},
        )
        assert deload_card is not None and "已选择：接受降载" in deload_card.markdown_body

        # 4. 当日曾触发医疗安全熔断 -> 点击旧卡「照常练」同样被服务端拦截
        async with AsyncSessionLocal() as session:
            blk_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=wed,
                    complaint_text="突然胸痛呼吸困难",
                ),
            )
            assert blk_res.safety_blocked is True

        safe_rejected = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=safety_old_card_id,
            action_id="readiness_keep_plan",
            value={"action_id": "readiness_keep_plan", "local_date": wed.isoformat()},
        )
        assert safe_rejected is not None and safe_rejected.theme == "red"
        assert "请先咨询医生" in safe_rejected.markdown_body
        assert safe_rejected.actions == []
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)


async def test_m3a_rework_green_reeval_undoes_auto_deload_and_respects_user_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_grn_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 测自动降载后转绿撤销
    wed = date(2026, 5, 6)  # 测用户手动按钮选择后转绿保留
    btn_msg_id = f"om_grn_btn_{suffix}"
    idem_keys = [f"feishu_card_action:{btn_msg_id}"]
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)

        # Case A: 自动降载（readiness_auto）-> 转绿且超防抖阈值 -> 撤销覆盖恢复 4 组并入队投影
        async with AsyncSessionLocal() as session:
            y_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=mon,
                    sleep_hours=5.5,
                    subjective_sleep_score=2,
                    subjective_energy=2,
                ),
                override_source="readiness_auto",
            )
            assert y_res.readiness is not None and y_res.readiness.zone == "yellow"
            eff_deload = await get_effective_day(session, user_id, mon)
            assert eff_deload is not None and eff_deload.exercises[0].sets == 3

        # 清理早先入队的投影，确保本次转绿会重新入队
        async with AsyncSessionLocal() as session:
            await session.execute(delete(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{user_id}%")))
            await session.commit()

        async with AsyncSessionLocal() as session:
            g_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=mon,
                    sleep_hours=8.5,
                    subjective_sleep_score=5,
                    subjective_energy=5,
                ),
            )
            assert g_res.readiness is not None and g_res.readiness.zone == "green"
            assert g_res.plan_adjusted is True
            assert g_res.adjusted_day is not None and g_res.adjusted_day.exercises[0].sets == 4

        async with AsyncSessionLocal() as session:
            ovr_mon = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == mon,
                    )
                )
            ).scalar_one()
            assert ovr_mon.mode == "keep"
            eff_restored = await get_effective_day(session, user_id, mon)
            assert eff_restored is not None and eff_restored.exercises[0].sets == 4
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
            assert "calendar_sync_plan" in job_types

        # Case B: 手动按钮选择降载（readiness_button）-> 转绿后保持 3 组且文案说明保留选择
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        btn_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=btn_msg_id,
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": wed.isoformat()},
        )
        assert btn_card is not None

        async with AsyncSessionLocal() as session:
            g_keep_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=wed,
                    sleep_hours=8.5,
                    subjective_sleep_score=5,
                    subjective_energy=5,
                ),
            )
            assert g_keep_res.readiness is not None and g_keep_res.readiness.zone == "green"
            assert g_keep_res.plan_adjusted is False
            assert "已保留你之前的选择" in g_keep_res.adjustment_summary
            assert g_keep_res.adjusted_day is not None
            assert g_keep_res.adjusted_day.exercises[0].sets == 3

        async with AsyncSessionLocal() as session:
            eff_wed = await get_effective_day(session, user_id, wed)
            assert eff_wed is not None and eff_wed.exercises[0].sets == 3
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)


async def test_m3a_rework_concurrent_proactive_dispatch_sends_once() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_conc_{suffix}"
    mon_0735_utc = datetime(2026, 5, 3, 23, 35, tzinfo=UTC)  # 周一 07:35 CST
    wed_0735_utc = datetime(2026, 5, 5, 23, 35, tzinfo=UTC)  # 周三 07:35 CST（测异常释放占位）

    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai", weekdays=(1, 3, 5))

        calls: list[tuple[str, str]] = []

        async def _slow_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            await asyncio.sleep(0.05)
            calls.append((uid, etype))
            return f"om_conc_{len(calls)}"

        async def _dispatch_once() -> Any:
            async with AsyncSessionLocal() as session:
                evt = await dispatch_morning_checkin(
                    session,
                    user_id=user_id,
                    now_utc=mon_0735_utc,
                    notify_fn=_slow_notify,
                )
                await session.commit()
                return evt

        # 两个协程并发派发同一用户同一事件 -> 原子占位保证 notify_fn 严格仅调用 1 次
        evt1, evt2 = await asyncio.gather(_dispatch_once(), _dispatch_once())
        assert len(calls) == 1
        statuses = sorted([(e.sent, e.reason) for e in (evt1, evt2) if e is not None])
        assert statuses == [(False, "cooldown"), (True, "dispatched")]

        # 发送抛异常时自动删除占位键，后续重试可正常发送
        raise_once = True

        async def _raising_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            nonlocal raise_once
            if raise_once:
                raise_once = False
                raise RuntimeError("模拟飞书网络抖动")
            calls.append((uid, etype))
            return "om_recovered"

        with pytest.raises(RuntimeError, match="模拟飞书网络抖动"):
            async with AsyncSessionLocal() as session:
                await dispatch_morning_checkin(
                    session,
                    user_id=user_id,
                    now_utc=wed_0735_utc,
                    notify_fn=_raising_notify,
                )

        async with AsyncSessionLocal() as session:
            cd_after_err = await session.get(
                EventIdempotencyLog,
                f"proactive:{user_id}:2026-05-06:morning_checkin",
            )
            assert cd_after_err is None
            retry_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=wed_0735_utc,
                notify_fn=_raising_notify,
            )
            await session.commit()
            assert retry_evt is not None and retry_evt.sent is True
            assert len(calls) == 2
    finally:
        await _cleanup_m3a_user(user_id)


# =============================================================================
# 7. 第 2 轮返工回归：聊天熔断写当日标记、熔断日拒全三按钮、抑制晨晚训练提问
# =============================================================================


async def test_m3a_rework2_chat_safety_block_rejects_all_buttons_and_suppresses_proactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_sblk2_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 熔断日（周一训练日）
    wed = date(2026, 5, 6)  # 普通红灯日（周三训练日，未熔断）
    old_card_ids = [f"om_sblk2_{i}_{suffix}" for i in range(1, 5)]
    idem_keys = [f"feishu_card_action:{mid}" for mid in old_card_ids]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5), sets=4)

        # 1. 周一早先评估为黄灯（生成 deload 覆盖，对应旧黄灯卡片）
        async with AsyncSessionLocal() as session:
            y_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="manual_checkin",
                    local_date=mon,
                    sleep_hours=6.0,
                    subjective_sleep_score=3,
                    subjective_energy=2,
                ),
            )
            assert y_res.readiness is not None and y_res.readiness.zone == "yellow"

        # 2. 用户直接在聊天窗口输入高危主诉 -> orchestrator 第 1 步熔断并写入当日标记
        monkeypatch.setattr("app.agent.orchestrator.resolve_local_date", lambda tz, ov=None: mon)
        async with AsyncSessionLocal() as session:
            chat_reply = await handle_coach_message(
                session,
                user_id=user_id,
                text="我今天突然胸口疼、头晕喘不上气",
                is_sandbox=False,
            )
            assert chat_reply.intent == "safety_blocked"

        async with AsyncSessionLocal() as session:
            marker = await session.get(
                EventIdempotencyLog,
                f"safety_blocked_day:{user_id}:{mon.isoformat()}",
            )
            assert marker is not None

        # 3. 熔断日点击旧黄灯卡片的全部三个准备度按钮 -> 全部拒绝，红色安全卡且无训练按钮
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=False)
        for idx, action_id in enumerate(
            ("readiness_keep_plan", "readiness_accept_deload", "readiness_active_recovery")
        ):
            blocked = await adapter.handle_card_action_async(
                open_id=open_id,
                open_message_id=old_card_ids[idx],
                action_id=action_id,
                value={"action_id": action_id, "local_date": mon.isoformat()},
            )
            assert blocked is not None
            assert blocked.theme == "red"
            assert "请先咨询医生。今天不再安排训练" in blocked.markdown_body
            assert blocked.actions == []

        # 校验原覆盖未被三个被拒按钮改写
        async with AsyncSessionLocal() as session:
            ovr_mon = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == mon,
                    )
                )
            ).scalar_one()
            assert ovr_mon.mode == "deload"

        # 4. 熔断日主动引擎：07:35 不发晨间问候，21:05 无饮食时不发空卡（不问「今天练了吗」）
        sent_proactive: list[tuple[str, str, dict[str, Any]]] = []

        async def _capture_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            sent_proactive.append((uid, etype, payload))
            return f"om_p_{len(sent_proactive)}"

        async with AsyncSessionLocal() as session:
            m_evt = await dispatch_morning_checkin(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 3, 23, 35, tzinfo=UTC),  # 周一 07:35 CST
                notify_fn=_capture_notify,
            )
            e_evt = await dispatch_evening_check(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 13, 5, tzinfo=UTC),  # 周一 21:05 CST
                notify_fn=_capture_notify,
            )
            assert m_evt is None
            assert e_evt is None
            assert sent_proactive == []

        # 熔断日若记录了饮食，21:05 只发饮食小结，绝不附带「今天练了吗」
        async with AsyncSessionLocal() as session:
            await insert_diet_log(
                session,
                user_id=user_id,
                local_date=mon,
                meal_type="lunch",
                logging_precision="fine",
                calories=520.0,
                protein_g=32.0,
                carbs_g=60.0,
                fat_g=14.0,
                items=[
                    MealFoodEstimate(
                        food_id="chicken_breast",
                        name="清淡午餐",
                        grams=250.0,
                        calories=520.0,
                        protein_g=32.0,
                        carbs_g=60.0,
                        fat_g=14.0,
                        confidence="high",
                    )
                ],
                client_request_id=f"sblk2_diet_{suffix}",
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            e_diet_only = await dispatch_evening_check(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 13, 5, tzinfo=UTC),
                notify_fn=_capture_notify,
            )
            await session.commit()
            assert e_diet_only is not None and e_diet_only.sent is True
            assert len(sent_proactive) == 1
            assert sent_proactive[0][2]["need_workout_checkin"] is False

        # 5. 普通红灯日（周三分数 < 50 但无熔断标记）：「接受降载」仍被允许
        async with AsyncSessionLocal() as session:
            red_res = await run_daily_adapt_service(
                session,
                user_id=user_id,
                is_sandbox=False,
                bio=BiometricInput(
                    source="nlp_inferred",
                    local_date=wed,
                    sleep_hours=4.0,
                    subjective_sleep_score=1,
                    subjective_energy=1,
                    doms={"chest": 5},
                ),
            )
            assert red_res.readiness is not None and red_res.readiness.zone == "red"

        ok_deload = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=old_card_ids[3],
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": wed.isoformat()},
        )
        assert ok_deload is not None and "已选择：接受降载" in ok_deload.markdown_body
    finally:
        await _cleanup_m3a_user(user_id, extra_idem_keys=idem_keys)
