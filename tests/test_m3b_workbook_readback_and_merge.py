import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter, build_proactive_card, render_feishu_card
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    EventIdempotencyLog,
    ProjectionMap,
    User,
    WorkoutLog,
)
from app.core.proactive import dispatch_evening_check
from app.core.repository import (
    ensure_user,
    get_recent_workout_logs,
    upsert_user_profile,
)
from app.projections.bitable_client import (
    BitableAppInfo,
    BitableFieldSpec,
    BitableRecord,
    BitableViewSpec,
)
from app.projections.outbox import OutboxWorker
from app.projections.workbook import (
    TARGET_WORKOUT,
    TARGET_WORKOUT_READBACK,
    WorkbookProjector,
    _hash_user_fields,
    parse_workout_row_user_fields,
    register_workbook_handlers,
)
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.metabolism import build_goal_policy
from app.tools.progression import evaluate_weekly_adaptation


async def _cleanup_m3b_user(user_id: str, extra_idem_keys: list[str] | None = None) -> None:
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
                    ExerciseItem(
                        exercise_id="dumbbell_row",
                        name="哑铃划船",
                        target_muscles=["back", "biceps"],
                        sets=3,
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
) -> str:
    profile = _sample_profile(tz=tz)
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
        await ensure_user(session, user_id, is_sandbox=False)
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
        self.update_calls: list[list[BitableRecord]] = []

    async def create_app(self, name: str, *, time_zone: str = "Asia/Shanghai") -> BitableAppInfo:
        self._seq += 1
        token = f"bascn_m3b_{self._seq}"
        return BitableAppInfo(app_token=token, url=f"https://feishu.cn/base/{token}")

    async def create_table(
        self, app_token: str, table_name: str, fields: list[BitableFieldSpec]
    ) -> str:
        self._seq += 1
        tid = f"tbl_m3b_{self._seq}"
        self.records[(app_token, tid)] = {}
        return tid

    async def create_view(self, app_token: str, table_id: str, spec: BitableViewSpec) -> str:
        self._seq += 1
        return f"vew_m3b_{self._seq}"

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
            rid = f"rec_m3b_{self._seq}"
            bucket[rid] = dict(fields)
            ids.append(rid)
        return ids

    async def batch_update_records(
        self,
        app_token: str,
        table_id: str,
        records: list[BitableRecord],
    ) -> None:
        self.update_calls.append(list(records))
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


class _FakeFeishuAdapter(FeishuChannelAdapter):
    def __init__(
        self,
        *,
        owner_open_id: str = "",
        workbook_projector: WorkbookProjector | None = None,
    ) -> None:
        self.app_id = "cli_m3b_fake"
        self._app_secret = "secret_m3b_fake"
        self.owner_open_id = owner_open_id
        self.is_sandbox = False
        self._workbook_projector = workbook_projector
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


async def _get_day_record_ids(user_id: str, target_date: date) -> dict[int, str]:
    prefix = f"{target_date.isoformat()}:"
    async with AsyncSessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.target == TARGET_WORKOUT,
                        ProjectionMap.entity_id.like(f"{prefix}%"),
                    )
                )
            )
            .scalars()
            .all()
        )
    return {int(r.entity_id.split(":", 1)[1]): r.target_id for r in rows}


# =============================================================================
# 1. 纯解析函数多形态输入 & 后端列严格隔离
# =============================================================================


def test_m3b_parse_workout_row_user_fields_lenient_and_backend_isolation() -> None:
    # 各种分隔符、kg 后缀、RPE 文本/数字、五种状态
    p1 = parse_workout_row_user_fields(
        {
            "实际重量": "62.5kg",
            "每组实际次数": "8,8,7",
            "RPE": "RPE 8",
            "完成状态": "已完成",
            "备注": "  状态不错  ",
            # 即使后端列被篡改也不应进入解析结果
            "动作": "被用户篡改的动作名",
            "目标组数×次数": "99×99",
        }
    )
    assert p1.weight_kg == 62.5
    assert p1.reps_per_set == (8, 8, 7)
    assert p1.rpe == 8
    assert p1.status == "completed"
    assert p1.notes == "状态不错"

    assert parse_workout_row_user_fields({"每组实际次数": "8，8，7"}).reps_per_set == (8, 8, 7)
    assert parse_workout_row_user_fields({"每组实际次数": "8 8 7"}).reps_per_set == (8, 8, 7)
    assert parse_workout_row_user_fields({"每组实际次数": "8/8/7"}).reps_per_set == (8, 8, 7)
    assert parse_workout_row_user_fields({"每组实际次数": 10}).reps_per_set == (10,)
    assert parse_workout_row_user_fields({"实际重量": "70 KG"}).weight_kg == 70.0
    assert parse_workout_row_user_fields({"完成状态": "部分完成"}).status == "partial"
    assert parse_workout_row_user_fields({"完成状态": "跳过"}).status == "skipped"
    assert parse_workout_row_user_fields({"完成状态": "已跳过"}).status == "skipped"
    assert parse_workout_row_user_fields({"完成状态": "待训练"}).status == "pending"
    assert parse_workout_row_user_fields({"完成状态": "计划已调整"}).status == "adjusted"

    # 非法值容错不抛错
    bad = parse_workout_row_user_fields(
        {
            "实际重量": "abc",
            "每组实际次数": "bad, -3, 0, 999",
            "RPE": "99",
            "完成状态": "未知状态",
        }
    )
    assert bad.weight_kg is None
    assert bad.reps_per_set == ()
    assert bad.rpe is None
    assert bad.status is None

    # 后端列改动不影响用户列哈希
    base_fields = {
        "动作": "杠铃卧推",
        "实际重量": 60,
        "每组实际次数": "8,8,8",
        "完成状态": "已完成",
    }
    tampered_backend = {**base_fields, "动作": "乱改的后端列", "计划版本": 999}
    assert _hash_user_fields(base_fields) == _hash_user_fields(tampered_backend)


# =============================================================================
# 2. 只读用户列 + 内容哈希增量回读（未变零写入，变化后更新）
# =============================================================================


async def test_m3b_readback_idempotency_and_incremental_update() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_rb_{suffix}"
    mon = date(2026, 5, 4)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        projector = WorkbookProjector(bitable)

        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        rec_ids = await _get_day_record_ids(user_id, mon)
        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]

        # 1. 空用户数据（仅建行默认「待训练」）-> 回读不写入 workout_logs
        async with AsyncSessionLocal() as session:
            empty_res = await projector.readback_day(session, user_id, mon)
            await session.commit()
            assert empty_res.wrote_workout_log is False
            logs = await get_recent_workout_logs(session, user_id, end_date=mon, days=1)
            assert logs == []

        # 2. 用户填写 2 行数据 + 故意篡改后端列「动作」-> 回读仍按生效课表取 exercise_id
        bucket[rec_ids[1]].update(
            {
                "动作": "乱改的动作名称",
                "实际重量": "65kg",
                "每组实际次数": "8,8,8,8",
                "RPE": 7,
                "完成状态": "已完成",
            }
        )
        bucket[rec_ids[2]].update(
            {
                "实际重量": 22.5,
                "每组实际次数": "10，10，10",
                "RPE": "8",
                "完成状态": "已完成",
            }
        )

        async with AsyncSessionLocal() as session:
            res1 = await projector.readback_day(session, user_id, mon)
            await session.commit()
            assert res1.changed is True
            assert res1.wrote_workout_log is True
            assert res1.status == "completed"
            assert res1.rpe_score == 8  # 取各行 RPE 最大值
            assert res1.sets_count == 2

        async with AsyncSessionLocal() as session:
            wlog = (
                await session.execute(select(WorkoutLog).where(WorkoutLog.user_id == user_id))
            ).scalar_one()
            first_recorded_at = wlog.recorded_at
            assert wlog.status == "completed"
            assert wlog.rpe_score == 8
            assert len(wlog.sets_detail) == 2
            assert wlog.sets_detail[0]["exercise_id"] == "barbell_bench_press"
            assert wlog.sets_detail[0]["sets_completed"] == 4
            assert wlog.sets_detail[0]["reps_completed"] == 8
            assert wlog.sets_detail[0]["weight_kg"] == 65.0
            assert wlog.sets_detail[0]["hit_target"] is True

        # 3. 仅篡改后端列，用户列未变 -> 增量判重跳过，零写入（recorded_at 不变）
        bucket[rec_ids[1]]["动作"] = "再次篡改后端列"
        async with AsyncSessionLocal() as session:
            res2 = await projector.readback_day(session, user_id, mon)
            await session.commit()
            assert res2.changed is False
            assert res2.skipped_unchanged is True
            wlog_after = (
                await session.execute(select(WorkoutLog).where(WorkoutLog.user_id == user_id))
            ).scalar_one()
            assert wlog_after.recorded_at == first_recorded_at

        # 4. 用户改低某组次数（7 < reps_min=8）-> 内容变化，重新回读更新 hit_target=False
        bucket[rec_ids[1]]["每组实际次数"] = "8/8/7/7"
        async with AsyncSessionLocal() as session:
            res3 = await projector.readback_day(session, user_id, mon)
            await session.commit()
            assert res3.changed is True
            wlog_updated = (
                await session.execute(select(WorkoutLog).where(WorkoutLog.user_id == user_id))
            ).scalar_one()
            assert wlog_updated.sets_detail[0]["reps_completed"] == 7
            assert wlog_updated.sets_detail[0]["hit_target"] is False

            # 验证 projection_map 中记录了回读哈希
            rb_maps = list(
                (
                    await session.execute(
                        select(ProjectionMap).where(
                            ProjectionMap.user_id == user_id,
                            ProjectionMap.target == TARGET_WORKOUT_READBACK,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(rb_maps) == 2
    finally:
        await _cleanup_m3b_user(user_id)


# =============================================================================
# 3. 跨渠道合并规则：卡片 RPE 优先、「今天没练」后表格补数据转 completed、全部跳过转 skipped
# =============================================================================


async def test_m3b_cross_channel_merge_card_rpe_priority_skip_override_and_all_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_mrg_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 测卡片 RPE 优先
    wed = date(2026, 5, 6)  # 测卡片「今天没练」-> 表格补数据转 completed
    fri = date(2026, 5, 8)  # 测全部「跳过」-> skipped
    card_done_id = f"om_mrg_done_{suffix}"
    card_skip_id = f"om_mrg_skip_{suffix}"
    idem_keys = [
        f"feishu_card_action:{card_done_id}",
        f"feishu_card_action:{card_skip_id}",
    ]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        projector = WorkbookProjector(bitable)
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, workbook_projector=projector)

        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]

        # A. 周一：卡片先点「练完了」提交 RPE=9，表格填组次与 RPE=6 -> 保留卡片 RPE=9 + 补齐组次
        mon_ids = await _get_day_record_ids(user_id, mon)
        done_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_done_id,
            action_id="evening_workout_done",
            value={"action_id": "evening_workout_done", "local_date": mon.isoformat()},
            form_value={"rpe_score": "9"},
        )
        assert done_card is not None

        bucket[mon_ids[1]].update(
            {"实际重量": 60, "每组实际次数": "8 8 8 8", "RPE": 6, "完成状态": "已完成"}
        )
        async with AsyncSessionLocal() as session:
            await projector.readback_day(session, user_id, mon)
            await session.commit()
            wlog_mon = (
                await session.execute(
                    select(WorkoutLog).where(
                        WorkoutLog.user_id == user_id,
                        WorkoutLog.local_date == mon,
                    )
                )
            ).scalar_one()
            assert wlog_mon.status == "completed"
            assert wlog_mon.rpe_score == 9  # 卡片 RPE 优先，不被表格的 6 覆盖
            assert len(wlog_mon.sets_detail) == 1
            assert wlog_mon.sets_detail[0]["weight_kg"] == 60.0

        # B. 周三：卡片先点「今天没练」-> skipped；随后表格补填数据 -> 转 completed 并记日志
        wed_ids = await _get_day_record_ids(user_id, wed)
        skip_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=card_skip_id,
            action_id="evening_workout_skipped",
            value={"action_id": "evening_workout_skipped", "local_date": wed.isoformat()},
        )
        assert skip_card is not None

        bucket[wed_ids[1]].update(
            {"实际重量": 55, "每组实际次数": "9,9,9", "RPE": 7, "完成状态": "部分完成"}
        )
        with caplog.at_level(logging.INFO, logger="app.core.repository"):
            async with AsyncSessionLocal() as session:
                await projector.readback_day(session, user_id, wed)
                await session.commit()
        assert any("skipped -> completed" in rec.message for rec in caplog.records)

        async with AsyncSessionLocal() as session:
            wlog_wed = (
                await session.execute(
                    select(WorkoutLog).where(
                        WorkoutLog.user_id == user_id,
                        WorkoutLog.local_date == wed,
                    )
                )
            ).scalar_one()
            assert wlog_wed.status == "completed"
            assert wlog_wed.rpe_score == 7
            assert len(wlog_wed.sets_detail) == 1

        # C. 周五：全部行均标记「跳过」-> status='skipped'
        fri_ids = await _get_day_record_ids(user_id, fri)
        bucket[fri_ids[1]]["完成状态"] = "跳过"
        bucket[fri_ids[2]]["完成状态"] = "已跳过"
        async with AsyncSessionLocal() as session:
            await projector.readback_day(session, user_id, fri)
            await session.commit()
            wlog_fri = (
                await session.execute(
                    select(WorkoutLog).where(
                        WorkoutLog.user_id == user_id,
                        WorkoutLog.local_date == fri,
                    )
                )
            ).scalar_one()
            assert wlog_fri.status == "skipped"
            assert wlog_fri.rpe_score is None
    finally:
        await _cleanup_m3b_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 4. 备注命中安全红线 -> 写熔断标记 + 红卡只推 1 次 + 当日训练按钮全拒
# =============================================================================


async def test_m3b_readback_safety_note_blocks_day_idempotent_red_card_and_rejects_buttons() -> (
    None
):
    suffix = uuid4().hex[:8]
    open_id = f"ou_rbsafe_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)
    btn_msg_id = f"om_rbsafe_btn_{suffix}"
    idem_keys = [f"feishu_card_action:{btn_msg_id}"]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        pushed_cards: list[tuple[str, CoachCard]] = []

        async def _fake_notifier(oid: str, card: CoachCard) -> str:
            pushed_cards.append((oid, card))
            return f"om_safe_{len(pushed_cards)}"

        projector = WorkbookProjector(bitable, notifier=_fake_notifier)
        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        pushed_cards.clear()  # 忽略初始化时的「训练本已就绪」卡片
        rec_ids = await _get_day_record_ids(user_id, mon)
        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]
        bucket[rec_ids[1]]["备注"] = "卧推第二组时胸口疼、眼前发黑"

        # 第 1 次回读 -> 写熔断标记并推送 1 张红卡
        async with AsyncSessionLocal() as session:
            rb1 = await projector.readback_day(session, user_id, mon)
            await session.commit()
            assert rb1.safety_blocked is True
            marker = await session.get(
                EventIdempotencyLog,
                f"safety_blocked_day:{user_id}:{mon.isoformat()}",
            )
            assert marker is not None
        assert len(pushed_cards) == 1
        assert pushed_cards[0][1].theme == "red"

        # 即使同记录其他列改动触发再次回读，相同备注内容不再重复推送红卡
        bucket[rec_ids[1]]["实际重量"] = 50
        async with AsyncSessionLocal() as session:
            await projector.readback_day(session, user_id, mon)
            await session.commit()
        assert len(pushed_cards) == 1

        # 当天点击任意准备度按钮均被服务端拒绝
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, workbook_projector=projector)
        blocked = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=btn_msg_id,
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": mon.isoformat()},
        )
        assert blocked is not None and blocked.theme == "red"
        assert blocked.actions == []
    finally:
        await _cleanup_m3b_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 5. 回写唯一例外：仅改「待训练」或空单元格，绝不覆盖用户已填状态与其他用户列
# =============================================================================


async def test_m3b_card_status_writeback_exception_preserves_user_filled_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_wbk_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)
    wed = date(2026, 5, 6)
    done_msg = f"om_wbk_done_{suffix}"
    skip_msg = f"om_wbk_skip_{suffix}"
    idem_keys = [
        f"feishu_card_action:{done_msg}",
        f"feishu_card_action:{skip_msg}",
    ]
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        projector = WorkbookProjector(bitable)
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, workbook_projector=projector)

        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]

        # 周一：Row 1 为「待训练」，Row 2 已被用户手填「部分完成」+ 实际重量=20
        mon_ids = await _get_day_record_ids(user_id, mon)
        bucket[mon_ids[2]]["完成状态"] = "部分完成"
        bucket[mon_ids[2]]["实际重量"] = 20

        # 周三：Row 1 为空单元格，Row 2 已被用户手填「已完成」
        wed_ids = await _get_day_record_ids(user_id, wed)
        bucket[wed_ids[1]]["完成状态"] = ""
        bucket[wed_ids[2]]["完成状态"] = "已完成"

        # 触发「练完了」与「今天没练」-> 入队 Outbox workbook_writeback_status
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=done_msg,
            action_id="evening_workout_done",
            value={"action_id": "evening_workout_done", "local_date": mon.isoformat()},
            form_value={"rpe_score": "8"},
        )
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=skip_msg,
            action_id="evening_workout_skipped",
            value={"action_id": "evening_workout_skipped", "local_date": wed.isoformat()},
        )

        # 用 OutboxWorker 消费全部回写任务
        worker = OutboxWorker(enable_daily_scheduler=False)
        register_workbook_handlers(worker, projector)
        now = datetime.now(UTC) + timedelta(seconds=1)
        while await worker.process_one(now=now):
            pass

        # 校验周一：Row 1 从「待训练」改为「已完成」；Row 2 保持「部分完成」且实际重量不变
        assert bucket[mon_ids[1]]["完成状态"] == "已完成"
        assert bucket[mon_ids[2]]["完成状态"] == "部分完成"
        assert bucket[mon_ids[2]]["实际重量"] == 20

        # 校验周三：Row 1 从空改为「跳过」；Row 2 保持「已完成」
        assert bucket[wed_ids[1]]["完成状态"] == "跳过"
        assert bucket[wed_ids[2]]["完成状态"] == "已完成"
    finally:
        await _cleanup_m3b_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 6. 四类事件驱动触发：21:00 前置回读与仅问 RPE、00:05 回读前一天、菜单手动同步
# =============================================================================


async def test_m3b_event_driven_triggers_pre_evening_rpe_only_0005_yesterday_and_menu_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_trg_{suffix}"
    user_id = f"feishu_{open_id}"
    mon = date(2026, 5, 4)  # 周一（测 21:00 前置回读 + 仅问 RPE + 00:05 次日回读）
    wed = date(2026, 5, 6)  # 周三（测菜单手动同步）
    rpe_submit_msg = f"om_rpe_only_{suffix}"
    idem_keys = [f"feishu_card_action:{rpe_submit_msg}"]

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        projector = WorkbookProjector(bitable)
        adapter = _FakeFeishuAdapter(owner_open_id=open_id, workbook_projector=projector)

        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]

        # 1. 21:00 检查前：表格填了周一动作组次但缺 RPE -> 前置回读后仅问 RPE，不问「今天练了吗」
        mon_ids = await _get_day_record_ids(user_id, mon)
        bucket[mon_ids[1]].update({"实际重量": 60, "每组实际次数": "8,8,8,8", "完成状态": "已完成"})

        captured_evening: list[tuple[str, str, str, dict[str, Any]]] = []

        async def _capture_notify(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            captured_evening.append((uid, etype, msg, payload))
            return "om_eve_rpe"

        async with AsyncSessionLocal() as session:
            eve_evt = await dispatch_evening_check(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 4, 13, 5, tzinfo=UTC),  # 周一 21:05 CST
                notify_fn=_capture_notify,
                pre_evening_readback=projector.readback_day,
            )
            await session.commit()
            assert eve_evt is not None and eve_evt.sent is True
        assert len(captured_evening) == 1
        eve_payload = captured_evening[0][3]
        assert eve_payload["need_workout_checkin"] is False
        assert eve_payload["rpe_only_checkin"] is True
        rendered = render_feishu_card(
            build_proactive_card("evening_check", captured_evening[0][2], payload=eve_payload)
        )
        assert "今天练了吗" not in rendered["body"]["elements"][0]["content"]
        # 只有 form（提交 RPE），没有表单外的「今天没练」独立按钮
        assert [el["tag"] for el in rendered["body"]["elements"]] == ["markdown", "form"]

        # 在仅问 RPE 卡片上提交 RPE=8 -> 保留表格组次明细并补齐 RPE=8
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=rpe_submit_msg,
            action_id="evening_workout_done",
            value={
                "action_id": "evening_workout_done",
                "local_date": mon.isoformat(),
                "rpe_only": True,
            },
            form_value={"rpe_score": "8"},
        )
        async with AsyncSessionLocal() as session:
            wlog_mon = (
                await session.execute(
                    select(WorkoutLog).where(
                        WorkoutLog.user_id == user_id,
                        WorkoutLog.local_date == mon,
                    )
                )
            ).scalar_one()
            assert wlog_mon.rpe_score == 8
            assert len(wlog_mon.sets_detail) == 1

        # 2. 次日 00:05 触发点（周二 00:10 CST = 2026-05-04 16:10Z）-> 入队回读前一天（周一）
        bucket[mon_ids[2]].update(
            {"实际重量": 20, "每组实际次数": "12,12,12", "完成状态": "已完成"}
        )
        tue_0010_utc = datetime(2026, 5, 4, 16, 10, tzinfo=UTC)
        worker = OutboxWorker(enable_daily_scheduler=True, clock=lambda: tue_0010_utc)
        register_workbook_handlers(worker, projector)

        enq = await worker.enqueue_daily_workbook_jobs(now_utc=tue_0010_utc)
        assert enq >= 1
        async with AsyncSessionLocal() as session:
            rb_job = (
                await session.execute(
                    select(AsyncJob).where(
                        AsyncJob.dedupe_key == f"workbook_readback_day:{user_id}:{mon.isoformat()}"
                    )
                )
            ).scalar_one_or_none()
            assert rb_job is not None
            assert rb_job.payload["local_date"] == mon.isoformat()

        # 执行全部已入队任务（含前一天回读）-> 周一 Row 2 也被合并进 workout_logs
        run_now = datetime.now(UTC) + timedelta(seconds=1)
        processed_count = 0
        while await worker.process_one(now=run_now):
            processed_count += 1
        assert processed_count >= 1
        async with AsyncSessionLocal() as session:
            wlog_mon2 = (
                await session.execute(
                    select(WorkoutLog).where(
                        WorkoutLog.user_id == user_id,
                        WorkoutLog.local_date == mon,
                    )
                )
            ).scalar_one()
            assert len(wlog_mon2.sets_detail) == 2

        # 3. 菜单手动触发 `menu_sync_workbook`「同步训练记录」-> 立即回读当天（周三）
        wed_ids = await _get_day_record_ids(user_id, wed)
        bucket[wed_ids[1]].update(
            {"实际重量": 62.5, "每组实际次数": "10,10,10,10", "RPE": 7, "完成状态": "已完成"}
        )
        monkeypatch.setattr("app.channels.feishu.resolve_local_date", lambda tz, ov=None: wed)
        sync_card = await adapter.handle_bot_menu_async(open_id, "menu_sync_workbook")
        assert sync_card is not None
        assert sync_card.theme == "green"
        assert "已同步" in sync_card.title
        assert "1" in sync_card.markdown_body
    finally:
        await _cleanup_m3b_user(user_id, extra_idem_keys=idem_keys)


# =============================================================================
# 7. 渐进超负荷端到端：多维表格回读 -> workout_logs -> evaluate_weekly_adaptation
# =============================================================================


async def test_m3b_end_to_end_readback_to_weekly_progression() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_prog_{suffix}"
    mon = date(2026, 5, 4)
    wed = date(2026, 5, 6)
    sun = date(2026, 5, 10)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        bitable = _FakeBitableClient()
        projector = WorkbookProjector(bitable)

        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)
            await projector.sync_plan(session, user_id, today_override=mon)
            await session.commit()

        table_id = str(wb.table_ids["workout"])
        bucket = bitable.records[(wb.app_token, table_id)]

        # 连续 2 次训练日均达标且 RPE<=8 -> 表格回读写入 sets_detail（hit_target=True）
        for target_day in (mon, wed):
            day_ids = await _get_day_record_ids(user_id, target_day)
            bucket[day_ids[1]].update(
                {"实际重量": 60, "每组实际次数": "10,10,10,10", "RPE": 7, "完成状态": "已完成"}
            )
            bucket[day_ids[2]].update(
                {"实际重量": 20, "每组实际次数": "12,12,12", "RPE": 7, "完成状态": "已完成"}
            )
            async with AsyncSessionLocal() as session:
                rb = await projector.readback_day(session, user_id, target_day)
                await session.commit()
                assert rb.wrote_workout_log is True

        async with AsyncSessionLocal() as session:
            workout_logs = await get_recent_workout_logs(session, user_id, end_date=sun, days=7)
            assert len(workout_logs) == 2
            assert all(item["hit_target"] is True for w in workout_logs for item in w.sets_detail)

        profile = _sample_profile()
        policy, _ = build_goal_policy(profile)
        weekly_res = evaluate_weekly_adaptation(
            evaluated_date=sun,
            profile=profile,
            policy=policy,
            current_tdee_target=2000.0,
            bmr=1680.0,
            history_days=14,
            biometric_logs=[],
            diet_logs=[],
            workout_logs=workout_logs,
        )
        assert weekly_res.progression_action == "progress"
        assert "双渐进超负荷" in weekly_res.progression_summary
    finally:
        await _cleanup_m3b_user(user_id)
