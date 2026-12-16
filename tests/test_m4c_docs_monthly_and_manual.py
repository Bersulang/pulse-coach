from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter, build_proactive_card
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    BiometricLog,
    DietLog,
    EventIdempotencyLog,
    User,
    WorkoutLog,
)
from app.core.proactive import (
    dispatch_monthly_report,
    dispatch_weekly_review,
    register_proactive_handlers,
)
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_idempotent_response,
    get_projection_map,
    mark_safety_blocked_day,
    update_active_plan_with_optimistic_lock,
    upsert_feishu_workbook,
    upsert_idempotent_response,
    upsert_user_profile,
)
from app.projections.bitable_client import BitableAppInfo, BitableRecord
from app.projections.capabilities import CapabilityUnavailable, is_capability_unavailable
from app.projections.docs import (
    TARGET_DOC_MANUAL,
    DocsProjector,
    build_monthly_report_blocks,
    compute_monthly_report_data,
)
from app.projections.docs_client import CreatedDoc, DocBlock
from app.projections.outbox import OutboxWorker, compute_next_daily_trigger_utc
from app.projections.workbook import WorkbookProjector
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.catalog import load_exercises
from app.tools.metabolism import build_goal_policy
from app.tools.progression import compute_ema


async def _cleanup_m4c_user(user_id: str, extra_idem_keys: list[str] | None = None) -> None:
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


def _sample_profile(*, tz: str = "Asia/Shanghai", goal: str = "fat_loss") -> UserProfile:
    return UserProfile(
        gender="male",
        age=28,
        height_cm=175.0,
        weight_kg=75.0,
        goal=goal,  # type: ignore[arg-type]
        days_per_week=3,
        equipment=["barbell", "dumbbell", "bench", "pull_up_bar"],
        injuries=[],
        cooking_condition="self_cook",
        timezone=tz,
        baseline_sleep_hours=7.5,
        preferred_training_time="19:00",
        session_minutes=60,
        parq_confirmed=True,
        medical_red_flags=[],
    )


def _sample_workout_plan(
    weekdays: tuple[int, ...] = (1, 3, 5),
    *,
    include_pull_up: bool = False,
) -> WorkoutPlan:
    exercises = [
        ExerciseItem(
            exercise_id="barbell_bench_press",
            name="杠铃平板卧推",
            target_muscles=["chest", "triceps"],
            sets=4,
            reps_min=8,
            reps_max=10,
            rest_seconds=90,
            target_weight_kg=62.5,
        ),
        ExerciseItem(
            exercise_id="goblet_squat",
            name="哑铃高脚杯深蹲",
            target_muscles=["quads", "glutes"],
            sets=3,
            reps_min=10,
            reps_max=12,
            rest_seconds=90,
        ),
    ]
    if include_pull_up:
        exercises.append(
            ExerciseItem(
                exercise_id="pull_up",
                name="引体向上",
                target_muscles=["back", "biceps"],
                sets=3,
                reps_min=6,
                reps_max=10,
                rest_seconds=90,
            )
        )
    return WorkoutPlan(
        summary="三分化抗阻训练计划",
        weekly_schedule=[
            DailyWorkout(day_index=d, focus=f"训练日{d}", exercises=list(exercises))
            for d in weekdays
        ],
    )


async def _seed_user_plan(
    user_id: str,
    *,
    tz: str = "Asia/Shanghai",
    weekdays: tuple[int, ...] = (1, 3, 5),
    tdee_target: float = 2000.0,
    include_pull_up: bool = False,
) -> str:
    profile = _sample_profile(tz=tz)
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(weekdays=weekdays, include_pull_up=include_pull_up)
    diet_plan = DietPlan(
        target_calories=tdee_target,
        actual_calories=tdee_target,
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
                tdee_target=Decimal(str(tdee_target)),
            )
        )
        await session.commit()
    return plan_id


class _FakeDocsClient:
    def __init__(
        self,
        *,
        unavailable: bool = False,
        fail_append_once: bool = False,
    ) -> None:
        self._seq = 0
        self._blk_seq = 0
        self.unavailable = unavailable
        self.fail_append_once = fail_append_once
        self.created_docs: dict[str, str] = {}
        self.doc_blocks: dict[str, list[DocBlock]] = {}
        self.collaborators: list[tuple[str, str, str]] = []
        self.create_calls = 0
        self.append_calls = 0

    async def create_document(self, title: str) -> CreatedDoc:
        self.create_calls += 1
        if self.unavailable:
            raise CapabilityUnavailable("docs", "no permission to create docx", code=99991672)
        self._seq += 1
        doc_id = f"docx_m4c_{self._seq}"
        self.created_docs[doc_id] = title
        self.doc_blocks[doc_id] = []
        return CreatedDoc(document_id=doc_id, url=f"https://feishu.cn/docx/{doc_id}")

    async def append_blocks(self, document_id: str, blocks: list[DocBlock]) -> dict[str, str]:
        self.append_calls += 1
        if self.unavailable:
            raise CapabilityUnavailable("docs", "no permission to append blocks", code=99991672)
        if self.fail_append_once:
            self.fail_append_once = False
            raise RuntimeError("transient network glitch during append_blocks")
        self.doc_blocks.setdefault(document_id, []).extend(blocks)
        anchors: dict[str, str] = {}
        for blk in blocks:
            self._blk_seq += 1
            if blk.anchor_key:
                anchors[blk.anchor_key] = f"blk_{self._blk_seq}"
        return anchors

    async def add_collaborator(
        self,
        document_id: str,
        open_id: str,
        *,
        perm: str = "view",
    ) -> None:
        if self.unavailable:
            raise CapabilityUnavailable("docs", "no permission to share docx", code=99991679)
        self.collaborators.append((document_id, open_id, perm))


class _FakeBitableClient:
    def __init__(self) -> None:
        self._seq = 0
        self.records: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    async def create_app(self, name: str, *, time_zone: str = "Asia/Shanghai") -> BitableAppInfo:
        self._seq += 1
        token = f"app_m4c_{self._seq}"
        return BitableAppInfo(app_token=token, url=f"https://feishu.cn/base/{token}")

    async def create_table(self, app_token: str, table_name: str, fields: list[Any]) -> str:
        self._seq += 1
        tid = f"tbl_{self._seq}"
        self.records[(app_token, tid)] = {}
        return tid

    async def create_view(self, app_token: str, table_id: str, view_spec: Any) -> str:
        self._seq += 1
        return f"vew_{self._seq}"

    async def add_collaborator(
        self, app_token: str, open_id: str, *, perm: str = "full_access"
    ) -> None:
        return None

    async def batch_create_records(
        self,
        app_token: str,
        table_id: str,
        rows: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> list[str]:
        bucket = self.records.setdefault((app_token, table_id), {})
        ids: list[str] = []
        for row in rows:
            self._seq += 1
            rid = f"rec_{self._seq}"
            bucket[rid] = dict(row)
            ids.append(rid)
        return ids

    async def batch_update_records(
        self, app_token: str, table_id: str, records: list[BitableRecord]
    ) -> None:
        bucket = self.records.setdefault((app_token, table_id), {})
        for rec in records:
            bucket.setdefault(rec.record_id, {}).update(rec.fields)

    async def batch_delete_records(
        self, app_token: str, table_id: str, record_ids: list[str]
    ) -> None:
        bucket = self.records.setdefault((app_token, table_id), {})
        for rid in record_ids:
            bucket.pop(rid, None)

    async def list_records(self, app_token: str, table_id: str) -> list[BitableRecord]:
        bucket = self.records.get((app_token, table_id), {})
        return [BitableRecord(record_id=rid, fields=dict(f)) for rid, f in bucket.items()]


class _FakeFeishuAdapter(FeishuChannelAdapter):
    def __init__(self, *, owner_open_id: str = "") -> None:
        super().__init__(app_id="cli_test", app_secret="sec_test", owner_open_id=owner_open_id)
        self.sent_cards: list[tuple[str, CoachCard, str]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self._msg_seq = 0

    async def send_card(self, open_id: str, card: CoachCard) -> str:
        self._msg_seq += 1
        mid = f"om_m4c_{self._msg_seq}"
        self.sent_cards.append((open_id, card, mid))
        return mid

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        self.updated_cards.append((message_id, card))
        return True


# =============================================================================
# 1. data/exercises.json：28 个动作全部具备 cues(2-4) 与 common_mistakes(1-3)
# =============================================================================


def test_m4c_exercises_catalog_cues_and_mistakes_coverage() -> None:
    load_exercises.cache_clear()
    exercises = load_exercises()
    assert len(exercises) == 28
    for ex in exercises:
        assert 2 <= len(ex.cues) <= 4, f"{ex.exercise_id} cues 数量不在 2..4 范围内"
        assert 1 <= len(ex.common_mistakes) <= 3, (
            f"{ex.exercise_id} common_mistakes 数量不在 1..3 范围内"
        )
        assert all(c.strip() for c in ex.cues)
        assert all(m.strip() for m in ex.common_mistakes)


# =============================================================================
# 2. 月报统计逐项核对（0 LLM）与数据不足简短版
# =============================================================================


async def test_m4c_monthly_report_stats_accuracy_and_sparse_mode() -> None:
    suffix = uuid4().hex[:8]
    uid_full = f"feishu_ou_m4c_full_{suffix}"
    uid_sparse = f"feishu_ou_m4c_sparse_{suffix}"

    try:
        plan_full = await _seed_user_plan(uid_full, weekdays=(1, 3, 5), tdee_target=2000.0)
        await _seed_user_plan(uid_sparse, weekdays=(1, 3, 5), tdee_target=2000.0)

        async with AsyncSessionLocal() as session:
            # 登记训练本 URL 以便月报末尾附上
            await upsert_feishu_workbook(
                session,
                user_id=uid_full,
                app_token=f"app_wb_{suffix}",
                url=f"https://feishu.cn/base/app_wb_{suffix}",
                table_ids={"workout": "t1", "diet": "t2", "body": "t3"},
            )

            # 2026-05（31 天，周一/三/五共 13 个计划日）：
            # 6 次完成（RPE: 7,8,8,7,9,9 -> 均值 8.0），2 次跳过，1 次红灯恢复
            # 4 个动作重量变化：卧推 +5、深蹲 +10、硬拉 +15、侧平举 +2 -> Top3 为硬拉/深蹲/卧推
            completed_specs = [
                (
                    date(2026, 5, 1),
                    7,
                    [
                        {"exercise_id": "barbell_bench_press", "weight_kg": 60.0},
                        {"exercise_id": "goblet_squat", "weight_kg": 20.0},
                        {"exercise_id": "barbell_deadlift", "weight_kg": 80.0},
                        {"exercise_id": "dumbbell_lateral_raise", "weight_kg": 6.0},
                    ],
                ),
                (date(2026, 5, 4), 8, []),
                (date(2026, 5, 8), 8, []),
                (date(2026, 5, 11), 7, []),
                (date(2026, 5, 15), 9, []),
                (
                    date(2026, 5, 22),
                    9,
                    [
                        {"exercise_id": "barbell_bench_press", "weight_kg": 65.0},
                        {"exercise_id": "goblet_squat", "weight_kg": 30.0},
                        {"exercise_id": "barbell_deadlift", "weight_kg": 95.0},
                        {"exercise_id": "dumbbell_lateral_raise", "weight_kg": 8.0},
                    ],
                ),
            ]
            for d_cur, rpe, sets_detail in completed_specs:
                session.add(
                    WorkoutLog(
                        id=f"wlog_{uuid4().hex[:10]}",
                        user_id=uid_full,
                        plan_id=plan_full,
                        day_index=d_cur.isoweekday(),
                        local_date=d_cur,
                        status="completed",
                        rpe_score=rpe,
                        sets_detail=sets_detail,
                    )
                )
            for skip_d in (date(2026, 5, 6), date(2026, 5, 13)):
                session.add(
                    WorkoutLog(
                        id=f"wlog_{uuid4().hex[:10]}",
                        user_id=uid_full,
                        plan_id=plan_full,
                        day_index=skip_d.isoweekday(),
                        local_date=skip_d,
                        status="skipped",
                        rpe_score=None,
                        sets_detail=[],
                    )
                )
            session.add(
                WorkoutLog(
                    id=f"wlog_{uuid4().hex[:10]}",
                    user_id=uid_full,
                    plan_id=plan_full,
                    day_index=1,
                    local_date=date(2026, 5, 18),
                    status="skipped_recovery",
                    rpe_score=None,
                    sets_detail=[],
                )
            )

            # 2 次周复盘：05-10 已采纳，05-17 未采纳
            await upsert_idempotent_response(
                session,
                idempotency_key=f"proactive:{uid_full}:2026-05-10:weekly_review",
                event_type="proactive_weekly_review",
                snapshot={
                    "status": "sent",
                    "payload": {
                        "evaluated_date": "2026-05-10",
                        "progression_action": "progress",
                        "summary_message": "训练达标建议加重",
                    },
                },
            )
            await upsert_idempotent_response(
                session,
                idempotency_key=f"weekly_review_adopted:{uid_full}:2026-05-10",
                event_type="weekly_review_adopted",
                snapshot={"evaluated_date": "2026-05-10", "progression_action": "progress"},
            )
            await upsert_idempotent_response(
                session,
                idempotency_key=f"proactive:{uid_full}:2026-05-17:weekly_review",
                event_type="proactive_weekly_review",
                snapshot={
                    "status": "sent",
                    "payload": {
                        "evaluated_date": "2026-05-17",
                        "progression_action": "maintain",
                        "summary_message": "维持现有负荷",
                    },
                },
            )

            # 身体数据：4 天称重（76.0, 75.5, 75.0, 74.5）+ 6 天准备度（3 绿 / 2 黄 / 1 红）
            bio_specs = [
                (date(2026, 5, 2), Decimal("76.00"), 85),
                (date(2026, 5, 9), Decimal("75.50"), 80),
                (date(2026, 5, 16), Decimal("75.00"), 76),
                (date(2026, 5, 23), Decimal("74.50"), 65),
                (date(2026, 5, 24), None, 55),
                (date(2026, 5, 25), None, 40),
            ]
            for d_cur, wt, rd in bio_specs:
                session.add(
                    BiometricLog(
                        id=f"bio_{uuid4().hex[:10]}",
                        user_id=uid_full,
                        local_date=d_cur,
                        source="manual_checkin",
                        weight_kg=wt,
                        readiness_score=rd,
                    )
                )

            # 饮食：10 天记录（前 8 天 fine 1900 kcal，后 2 天 rough 2400 kcal，日均 2000）
            for idx in range(10):
                d_cur = date(2026, 5, 1 + idx)
                is_fine = idx < 8
                session.add(
                    DietLog(
                        id=f"dlog_{uuid4().hex[:10]}",
                        user_id=uid_full,
                        local_date=d_cur,
                        meal_type="lunch",
                        logging_precision="fine" if is_fine else "rough",
                        calories=Decimal("1900.0" if is_fine else "2400.0"),
                        protein_g=Decimal("130.0"),
                        carbs_g=Decimal("190.0"),
                        fat_g=Decimal("55.0"),
                        foods_json=[],
                        client_request_id=f"req_{uuid4().hex[:10]}",
                    )
                )

            # 稀疏用户仅记录 3 天（< 7 天）
            for day_n in (2, 5, 9):
                session.add(
                    BiometricLog(
                        id=f"bio_{uuid4().hex[:10]}",
                        user_id=uid_sparse,
                        local_date=date(2026, 5, day_n),
                        source="manual_checkin",
                        weight_kg=Decimal("75.00"),
                    )
                )
            await session.commit()

            data = await compute_monthly_report_data(session, uid_full, year=2026, month=5)
            assert data.is_sparse is False
            assert data.days_in_month == 31
            assert data.planned_days == 13
            assert data.completed_sessions == 6
            assert data.skipped_sessions == 2
            assert data.recovery_sessions == 1
            assert data.completion_rate == round(6 / 13, 3)
            assert data.avg_rpe == 8.0
            assert len(data.weekly_buckets) == 5

            # 周复盘采纳与否
            assert len(data.weekly_reviews) == 2
            assert data.weekly_reviews[0].evaluated_date == "2026-05-10"
            assert data.weekly_reviews[0].adopted is True
            assert data.weekly_reviews[1].evaluated_date == "2026-05-17"
            assert data.weekly_reviews[1].adopted is False

            # 重量变化 Top 3：硬拉(+15) > 深蹲(+10) > 卧推(+5)，侧平举(+2)不入前3
            assert [x.exercise_id for x in data.top_weight_changes] == [
                "barbell_deadlift",
                "goblet_squat",
                "barbell_bench_press",
            ]
            assert [x.delta_kg for x in data.top_weight_changes] == [15.0, 10.0, 5.0]

            # 体重 EMA 与准备度分布
            expected_ema = compute_ema([76.0, 75.5, 75.0, 74.5])
            assert data.start_weight_ema_kg == round(expected_ema[0], 2)
            assert data.end_weight_ema_kg == round(expected_ema[-1], 2)
            assert data.weight_delta_kg == round(
                round(expected_ema[-1], 2) - round(expected_ema[0], 2), 2
            )
            assert (
                data.readiness_green_days,
                data.readiness_yellow_days,
                data.readiness_red_days,
            ) == (3, 2, 1)

            # 饮食统计
            assert data.diet_recorded_days == 10
            assert data.fine_diet_days == 8
            assert data.fine_diet_rate == round(8 / 31, 2)
            assert data.avg_daily_calories == 2000.0
            assert data.target_calories == 2000.0

            # 完成率 46% < 60% -> 下月关注点命中降低每周训练天数规则
            assert any("降低每周训练天数" in f for f in data.next_month_focus)

            blocks = build_monthly_report_blocks(data)
            assert any(b.kind == "table" and len(b.rows) == 6 for b in blocks)
            joined_text = "\n".join(b.text for b in blocks if b.text)
            assert "趋势图请在训练本的仪表盘中查看" in joined_text
            assert f"https://feishu.cn/base/app_wb_{suffix}" in joined_text

            # 稀疏用户 -> 简短版，不硬凑完整统计表
            sparse_data = await compute_monthly_report_data(session, uid_sparse, year=2026, month=5)
            assert sparse_data.is_sparse is True
            assert sparse_data.recorded_days == 3
            sparse_blocks = build_monthly_report_blocks(sparse_data)
            assert not any(b.kind == "table" for b in sparse_blocks)
            assert any("本月记录较少" in b.text for b in sparse_blocks)
    finally:
        await _cleanup_m4c_user(uid_full)
        await _cleanup_m4c_user(uid_sparse)


# =============================================================================
# 3. 每月 1 日 09:00 多时区触发、熔断日顺延、文档重试不重创、年月幂等与带链接卡片
# =============================================================================


async def test_m4c_monthly_report_multi_tz_idempotency_deferral_retry_and_card() -> None:
    # A. 每月 1 日 09:00 多时区触发点计算
    cache = {
        "feishu_sh": ("Asia/Shanghai", True, False),
        "feishu_la": ("America/Los_Angeles", True, False),
    }
    # 2026-06-01 00:30Z -> 上海 08:30 CST（下一触发点 09:00 CST = 01:00Z）
    t_sh = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 6, 1, 0, 30, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t_sh == datetime(2026, 6, 1, 1, 0, tzinfo=UTC)

    # 2026-06-01 15:30Z -> 上海 23:30 CST，LA 08:30 PDT（下一触发点 09:00 PDT = 16:00Z）
    t_la = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 6, 1, 15, 30, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t_la == datetime(2026, 6, 1, 16, 0, tzinfo=UTC)

    # B. 熔断日顺延 + 重试不重复建文档 + 按 (user_id, YYYY-MM) 幂等 + 卡片带「打开月报」链接
    suffix = uuid4().hex[:8]
    open_id = f"ou_m4c_mon_{suffix}"
    user_id = f"feishu_{open_id}"
    june1_0905_utc = datetime(2026, 6, 1, 1, 5, tzinfo=UTC)  # 2026-06-01 09:05 CST
    june2_0905_utc = datetime(2026, 6, 2, 1, 5, tzinfo=UTC)  # 2026-06-02 09:05 CST

    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai")
        async with AsyncSessionLocal() as session:
            # 6 月 1 日设为安全熔断日 -> 当天不发月报并写入顺延标记
            await mark_safety_blocked_day(
                session,
                user_id=user_id,
                local_date=date(2026, 6, 1),
                message="安全熔断测试",
            )
            await session.commit()

        fake_docs = _FakeDocsClient(fail_append_once=True)
        docs_projector = DocsProjector(fake_docs)
        delivered: list[tuple[str, str, dict[str, Any]]] = []

        async def _notify_ok(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            delivered.append((uid, etype, payload))
            return f"om_mon_{len(delivered)}"

        # 1. 6 月 1 日 09:05（熔断日）-> 静默顺延，不建文档也不发卡
        async with AsyncSessionLocal() as session:
            evt_day1 = await dispatch_monthly_report(
                session,
                user_id=user_id,
                now_utc=june1_0905_utc,
                notify_fn=_notify_ok,
                docs_projector=docs_projector,
            )
            assert evt_day1 is None
            assert fake_docs.create_calls == 0
            assert delivered == []
            defer = await get_idempotent_response(
                session, f"monthly_report_defer:{user_id}:2026-05"
            )
            assert defer is not None and defer["defer_until"] == "2026-06-02"

        # 2. 6 月 2 日 09:05 Outbox 调度 -> 首次 append_blocks 失败，Outbox 退避重试时不重复建文档
        worker = OutboxWorker(base_backoff_seconds=5, clock=lambda: june2_0905_utc)
        register_proactive_handlers(
            worker,
            notify_fn=_notify_ok,
            docs_projector=docs_projector,
        )
        enqueued = await worker.enqueue_daily_workbook_jobs(now_utc=june2_0905_utc)
        assert enqueued >= 1

        t0 = datetime.now(UTC) + timedelta(seconds=1)
        # 消费至月报首次尝试（append_blocks 抛出瞬时异常，但 document_id 已落库）
        for _ in range(10):
            if not await worker.process_one(now=t0):
                break
        assert fake_docs.create_calls == 1
        assert len([d for d in delivered if d[1] == "monthly_report"]) == 0

        # 退避到期后重试 -> 复用已落库 document_id，绝不二次调用 create_document
        t1 = t0 + timedelta(seconds=10)
        for _ in range(10):
            if not await worker.process_one(now=t1):
                break
        assert fake_docs.create_calls == 1
        monthly_deliveries = [d for d in delivered if d[0] == user_id and d[1] == "monthly_report"]
        assert len(monthly_deliveries) == 1
        doc_url = monthly_deliveries[0][2]["doc_url"]
        assert doc_url == "https://feishu.cn/docx/docx_m4c_1"

        # 验证卡片结构带「打开月报」URL 按钮
        card = build_proactive_card("monthly_report", "fallback", payload=monthly_deliveries[0][2])
        assert "2026 年 5 月" in card.title
        assert len(card.actions) == 1
        assert card.actions[0].label == "打开月报"
        assert card.actions[0].url == doc_url

        # 3. 同一 (user_id, 2026-05) 再次触发 -> 命中幂等，不重复发送也不重复建文档
        async with AsyncSessionLocal() as session:
            evt_dup = await dispatch_monthly_report(
                session,
                user_id=user_id,
                now_utc=june2_0905_utc + timedelta(hours=1),
                notify_fn=_notify_ok,
                docs_projector=docs_projector,
            )
            assert evt_dup is not None
            assert evt_dup.sent is False and evt_dup.reason == "cooldown"
            assert fake_docs.create_calls == 1
    finally:
        await _cleanup_m4c_user(user_id)


# =============================================================================
# 4. docs 能力降级（仅发一次说明卡 + 月报降级摘要）与「重新开启文档」恢复
# =============================================================================


async def test_m4c_docs_capability_degrade_and_reenable_command() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m4c_deg_{suffix}"
    user_id = f"feishu_{open_id}"
    extra_keys: list[str] = []

    try:
        await _seed_user_plan(user_id, tz="Asia/Shanghai")
        adapter = _FakeFeishuAdapter(owner_open_id=open_id)
        fake_docs = _FakeDocsClient(unavailable=True)
        docs_projector = DocsProjector(fake_docs, notifier=adapter.send_card)

        delivered_cards: list[CoachCard] = []

        async def _notify_card(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            delivered_cards.append(build_proactive_card(etype, msg, payload=payload))
            return f"om_deg_{len(delivered_cards)}"

        # 1. 月报遇 docs 权限不足 -> 发 1 次降级说明卡，月报降级为卡片文字摘要（无链接按钮）
        async with AsyncSessionLocal() as session:
            evt = await dispatch_monthly_report(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 6, 1, 1, 5, tzinfo=UTC),
                notify_fn=_notify_card,
                docs_projector=docs_projector,
            )
            assert evt is not None and evt.sent is True
            assert await is_capability_unavailable(session, user_id, "docs") is True

        unavailable_notices = [c for _, c, _ in adapter.sent_cards if "云文档" in c.title]
        assert len(unavailable_notices) == 1
        assert "重新开启文档" in unavailable_notices[0].markdown_body
        assert len(delivered_cards) == 1
        assert delivered_cards[0].actions == []  # 降级为纯卡片摘要，无打开链接按钮
        assert "趋势图请在训练本的仪表盘中查看" in delivered_cards[0].markdown_body

        # 2. 再次尝试动作手册同步 -> 已被标记不可用，不再调用 API 也不重复发说明卡
        calls_before = fake_docs.create_calls
        async with AsyncSessionLocal() as session:
            manual_url = await docs_projector.sync_exercise_manual(session, user_id)
            assert manual_url is None
        assert fake_docs.create_calls == calls_before
        assert len([c for _, c, _ in adapter.sent_cards if "云文档" in c.title]) == 1

        # 3. 发送「重新同步日历」-> 绝不清除 docs 不可用标记
        cal_msg = f"msg_cal_{suffix}"
        extra_keys.append(f"feishu_msg:{cal_msg}")
        await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=cal_msg,
            text="重新同步日历",
        )
        async with AsyncSessionLocal() as session:
            assert await is_capability_unavailable(session, user_id, "docs") is True

        # 4. 发送「重新开启文档」-> 清除 docs 不可用标记并入队动作手册重建
        docs_msg = f"msg_docs_{suffix}"
        extra_keys.append(f"feishu_msg:{docs_msg}")
        await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=docs_msg,
            text="重新开启文档",
        )
        async with AsyncSessionLocal() as session:
            assert await is_capability_unavailable(session, user_id, "docs") is False
            job = (
                await session.execute(
                    select(AsyncJob).where(
                        AsyncJob.dedupe_key == f"docs_sync_exercise_manual:{user_id}"
                    )
                )
            ).scalar_one_or_none()
            assert job is not None and job.job_type == "docs_sync_exercise_manual"
    finally:
        await _cleanup_m4c_user(user_id, extra_idem_keys=extra_keys)


# =============================================================================
# 5. 动作手册：仅收录当前计划动作、变化时新建替换不删旧文档、回填训练本链接列
# =============================================================================


async def test_m4c_exercise_manual_scope_rebuild_keep_old_and_workbook_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_docs_enabled", True)

    suffix = uuid4().hex[:8]
    open_id = f"ou_m4c_man_{suffix}"
    user_id = f"feishu_{open_id}"

    try:
        plan_id = await _seed_user_plan(user_id, weekdays=(1, 3, 5), include_pull_up=False)
        fake_docs = _FakeDocsClient()
        docs_projector = DocsProjector(fake_docs)

        # 1. 首次生成动作手册：仅包含计划中的 2 个动作（卧推、高脚杯深蹲），不含引体向上等其他动作
        async with AsyncSessionLocal() as session:
            url1 = await docs_projector.sync_exercise_manual(session, user_id)
        assert url1 == "https://feishu.cn/docx/docx_m4c_1"
        assert fake_docs.create_calls == 1
        assert ("docx_m4c_1", open_id, "view") in fake_docs.collaborators

        h2_titles = [b.text for b in fake_docs.doc_blocks["docx_m4c_1"] if b.kind == "heading2"]
        assert h2_titles == ["杠铃平板卧推", "哑铃高脚杯深蹲"]
        full_text_1 = "\n".join(b.text for b in fake_docs.doc_blocks["docx_m4c_1"] if b.text)
        assert "胸部" in full_text_1 and "杠铃" in full_text_1 and "62.5 kg" in full_text_1
        assert "如有疼痛请停止并咨询医生" in full_text_1
        assert "引体向上" not in full_text_1

        # 2. 训练本同步 -> 「动作说明链接」列自动填入带块锚点的手册链接
        fake_bitable = _FakeBitableClient()
        wb_projector = WorkbookProjector(fake_bitable)  # type: ignore[arg-type]
        async with AsyncSessionLocal() as session:
            await wb_projector.sync_plan(session, user_id, today_override=date(2026, 5, 11))

        wb_rows = [
            fields
            for bucket in fake_bitable.records.values()
            for fields in bucket.values()
            if "动作说明链接" in fields
        ]
        assert wb_rows
        bench_links = {r["动作说明链接"] for r in wb_rows if r.get("动作") == "杠铃平板卧推"}
        assert len(bench_links) == 1
        link_val = next(iter(bench_links))
        assert link_val.startswith("https://feishu.cn/docx/docx_m4c_1#blk_")

        # 3. 动作集合未变化时重复同步 -> 幂等不重建
        async with AsyncSessionLocal() as session:
            url_same = await docs_projector.sync_exercise_manual(session, user_id)
        assert url_same == url1
        assert fake_docs.create_calls == 1

        # 4. 周模板动作集合变化（新增引体向上）-> 新建文档并替换映射，旧文档保留不删除
        expanded_plan = _sample_workout_plan(weekdays=(1, 3, 5), include_pull_up=True)
        async with AsyncSessionLocal() as session:
            cur_plan = await get_active_plan(session, user_id)
            assert cur_plan is not None
            await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=user_id,
                expected_version=cur_plan.plan_version,
                workout_plan=expanded_plan.model_dump(mode="json"),
            )
            await session.commit()

            url2 = await docs_projector.sync_exercise_manual(session, user_id)
            mapped = await get_projection_map(
                session,
                user_id=user_id,
                entity_type="exercise_manual",
                entity_id="current",
                target=TARGET_DOC_MANUAL,
            )

        assert url2 == "https://feishu.cn/docx/docx_m4c_2"
        assert fake_docs.create_calls == 2
        assert mapped is not None and mapped.target_id == "docx_m4c_2"
        # 旧文档保留不删除
        assert "docx_m4c_1" in fake_docs.created_docs
        assert "docx_m4c_2" in fake_docs.created_docs
        h2_titles_2 = [b.text for b in fake_docs.doc_blocks["docx_m4c_2"] if b.kind == "heading2"]
        assert h2_titles_2 == ["杠铃平板卧推", "哑铃高脚杯深蹲", "引体向上"]
    finally:
        await _cleanup_m4c_user(user_id)


# =============================================================================
# 6. 菜单「本周复盘」两种状态：无缓存提示周日 20:00 / 有缓存重发该复盘卡片
# =============================================================================


async def test_m4c_menu_weekly_review_cached_vs_empty() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m4c_menu_{suffix}"
    user_id = f"feishu_{open_id}"
    extra_keys: list[str] = []

    try:
        plan_id = await _seed_user_plan(user_id, tz="Asia/Shanghai")
        adapter = _FakeFeishuAdapter(owner_open_id=open_id)

        # 1. 有生效计划但尚无周复盘缓存 -> 提示「每周日 20:00 自动推送复盘」
        card_empty = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_weekly_review",
            event_id=f"evt_m4c_empty_{suffix}",
        )
        extra_keys.append(f"feishu_menu:evt_m4c_empty_{suffix}")
        assert card_empty is not None
        assert "每周日 20:00 自动推送复盘" in card_empty.markdown_body
        assert card_empty.actions == []

        # 2. 触发一次周复盘并缓存后，再点菜单 -> 重发该周复盘卡片（含按钮并绑定新 msg_id 缓存）
        async with AsyncSessionLocal() as session:
            for d_idx, dt in ((1, date(2026, 5, 4)), (3, date(2026, 5, 6))):
                session.add(
                    WorkoutLog(
                        id=f"wlog_{uuid4().hex[:10]}",
                        user_id=user_id,
                        plan_id=plan_id,
                        day_index=d_idx,
                        local_date=dt,
                        status="completed",
                        rpe_score=7,
                        sets_detail=[],
                    )
                )
            await session.commit()

            async def _notify_wr(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
                mid = f"om_wr_seed_{suffix}"
                extra_keys.append(f"feishu_weekly_review:{mid}")
                return mid

            await dispatch_weekly_review(
                session,
                user_id=user_id,
                now_utc=datetime(2026, 5, 10, 12, 5, tzinfo=UTC),
                notify_fn=_notify_wr,
            )

        card_cached = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_weekly_review",
            event_id=f"evt_m4c_cached_{suffix}",
        )
        extra_keys.append(f"feishu_menu:evt_m4c_cached_{suffix}")
        assert card_cached is not None
        assert "周日复盘" in card_cached.title
        assert "1. 本周完成情况" in card_cached.markdown_body
        assert [a.action_id for a in card_cached.actions] == ["weekly_adopt", "weekly_dismiss"]

        last_sent_mid = adapter.sent_cards[-1][2]
        extra_keys.append(f"feishu_weekly_review:{last_sent_mid}")
        async with AsyncSessionLocal() as session:
            resent_cache = await get_idempotent_response(
                session, f"feishu_weekly_review:{last_sent_mid}"
            )
            assert resent_cache is not None
            assert resent_cache["evaluated_date"] == "2026-05-10"
    finally:
        await _cleanup_m4c_user(user_id, extra_idem_keys=extra_keys)
