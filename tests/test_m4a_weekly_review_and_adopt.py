from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select

from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter, build_proactive_card
from app.channels.feishu_daily import build_weekly_review_card
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    BiometricLog,
    DailySessionOverride,
    DietLog,
    EventIdempotencyLog,
    User,
    WorkoutLog,
)
from app.core.proactive import dispatch_weekly_review, register_proactive_handlers
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_daily_session_override,
    get_idempotent_response,
    mark_safety_blocked_day,
    upsert_daily_session_override,
    upsert_idempotent_response,
    upsert_user_profile,
)
from app.core.weekly_adapt import (
    adopt_weekly_review_service,
    serialize_weekly_review_snapshot,
)
from app.projections.bitable_client import BitableAppInfo, BitableRecord
from app.projections.calendar import CalendarProjector
from app.projections.calendar_client import CalendarEventInput
from app.projections.outbox import OutboxWorker, compute_next_daily_trigger_utc
from app.projections.workbook import WorkbookProjector
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.metabolism import build_goal_policy
from app.tools.progression import (
    BODYWEIGHT_ADVANCE_NOTE,
    apply_weekly_progress_to_plan,
    evaluate_weekly_adaptation,
)
from app.tools.readiness import build_deload_day


async def _cleanup_m4a_user(user_id: str, extra_idem_keys: list[str] | None = None) -> None:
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
    weight_kg: float = 75.0,
    goal: str = "fat_loss",
) -> UserProfile:
    return UserProfile(
        gender="male",
        age=28,
        height_cm=175.0,
        weight_kg=weight_kg,
        goal=goal,  # type: ignore[arg-type]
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
        summary="三分化抗阻与徒手混合计划",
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
                        exercise_id="push_up",
                        name="标准俯卧撑",
                        target_muscles=["chest", "shoulders"],
                        sets=3,
                        reps_min=8,
                        reps_max=10,
                        rest_seconds=60,
                    ),
                ],
            )
            for d in weekdays
        ],
    )


async def _seed_user_and_plan(
    user_id: str,
    *,
    tz: str = "Asia/Shanghai",
    weekdays: tuple[int, ...] = (1, 3, 5),
    tdee_target: float = 2000.0,
    bmr: float = 1650.0,
    created_days_ago: int = 21,
) -> str:
    profile = _sample_profile(tz=tz)
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(weekdays=weekdays)
    diet_plan = DietPlan(
        target_calories=tdee_target,
        actual_calories=tdee_target,
        protein_g=140.0,
        carbs_g=200.0,
        fat_g=60.0,
        meals=[],
    )
    plan_id = f"pln_{uuid4().hex[:12]}"
    created_at = datetime.now(UTC) - timedelta(days=created_days_ago)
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
                bmr=Decimal(str(bmr)),
                tdee_target=Decimal(str(tdee_target)),
                created_at=created_at,
            )
        )
        await session.commit()
    return plan_id


class _FakeFeishuAdapter(FeishuChannelAdapter):
    def __init__(self, *, owner_open_id: str = "") -> None:
        super().__init__(app_id="cli_test", app_secret="sec_test", owner_open_id=owner_open_id)
        self.sent_cards: list[tuple[str, CoachCard, str]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self._msg_seq = 0

    async def send_card(self, open_id: str, card: CoachCard) -> str:
        self._msg_seq += 1
        mid = f"om_m4a_{self._msg_seq}"
        self.sent_cards.append((open_id, card, mid))
        return mid

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        self.updated_cards.append((message_id, card))
        return True


class _FakeBitableClient:
    def __init__(self) -> None:
        self._seq = 0
        self.records: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    async def create_app(self, name: str, *, time_zone: str = "Asia/Shanghai") -> BitableAppInfo:
        self._seq += 1
        token = f"app_m4a_{self._seq}"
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
        created: list[str] = []
        for row in rows:
            self._seq += 1
            rid = f"rec_{self._seq}"
            bucket[rid] = dict(row)
            created.append(rid)
        return created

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


class _FakeCalendarClient:
    def __init__(self) -> None:
        self._seq = 0
        self.events: dict[tuple[str, str], CalendarEventInput] = {}

    async def create_calendar(self, summary: str, *, description: str = "") -> str:
        self._seq += 1
        return f"cal_m4a_{self._seq}"

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        self._seq += 1
        eid = f"evt_m4a_{self._seq}"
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


# =============================================================================
# 1. Bug #2 回归（skipped 不计失败）与 apply_weekly_progress_to_plan 纯函数规则
# =============================================================================


def test_m4a_skipped_not_failure_and_apply_weekly_progress_rules() -> None:
    profile = _sample_profile()
    policy, _ = build_goal_policy(profile)
    eval_date = date(2026, 5, 10)

    # A. 4 次 skipped + 2 次达标 completed -> 绝不误判 deload，而是 progress 且摘要含本周跳过次数
    logs_mixed = [
        {"local_date": date(2026, 5, 4), "status": "skipped", "rpe_score": None, "sets_detail": []},
        {"local_date": date(2026, 5, 5), "status": "skipped", "rpe_score": None, "sets_detail": []},
        {"local_date": date(2026, 5, 6), "status": "skipped", "rpe_score": None, "sets_detail": []},
        {"local_date": date(2026, 5, 7), "status": "skipped", "rpe_score": None, "sets_detail": []},
        {
            "local_date": date(2026, 5, 8),
            "status": "completed",
            "rpe_score": 7,
            "sets_detail": [
                {
                    "exercise_id": "barbell_bench_press",
                    "weight_kg": 60.0,
                    "reps": 10,
                    "hit_target": True,
                }
            ],
        },
        {
            "local_date": date(2026, 5, 9),
            "status": "completed",
            "rpe_score": 7,
            "sets_detail": [
                {
                    "exercise_id": "barbell_bench_press",
                    "weight_kg": 60.0,
                    "reps": 10,
                    "hit_target": True,
                }
            ],
        },
    ]
    res_mixed = evaluate_weekly_adaptation(
        evaluated_date=eval_date,
        profile=profile,
        policy=policy,
        current_tdee_target=2000.0,
        bmr=1650.0,
        history_days=14,
        biometric_logs=[],
        diet_logs=[],
        workout_logs=logs_mixed,
    )
    assert res_mixed.progression_action == "progress"
    assert res_mixed.completed_sessions == 2
    assert res_mixed.skipped_sessions == 4
    assert res_mixed.avg_rpe == 7.0
    assert "本周跳过 4 次" in res_mixed.progression_summary

    # B. 全部为 5 次 skipped -> 有效课次 0，维持 maintain，绝不触发 deload
    logs_only_skipped = [
        {"local_date": date(2026, 5, 4 + i), "status": "skipped", "rpe_score": None}
        for i in range(5)
    ]
    res_skip_only = evaluate_weekly_adaptation(
        evaluated_date=eval_date,
        profile=profile,
        policy=policy,
        current_tdee_target=2000.0,
        bmr=1650.0,
        history_days=14,
        biometric_logs=[],
        diet_logs=[],
        workout_logs=logs_only_skipped,
    )
    assert res_skip_only.progression_action == "maintain"
    assert res_skip_only.completed_sessions == 0
    assert res_skip_only.skipped_sessions == 5
    assert "本周跳过 5 次" in res_skip_only.progression_summary

    # C. apply_weekly_progress_to_plan 双渐进规则验证：
    # - 有重量且 reps_completed >= reps_max：加重 2.5%（0.5kg 取整且至少 +0.5kg）并清旧提示
    # - 有重量且 reps_completed 处于 [reps_min, reps_max)：不加重，target_note 写保持提示
    # - 徒手且 reps_completed >= reps_max：reps_max + 1（上限 +4）；在 [reps_min, reps_max) 则不变
    # - 缺少 reps_completed（仅有完成状态）：无论负重或徒手均不变
    plan = WorkoutPlan(
        summary="测试模板",
        weekly_schedule=[
            DailyWorkout(
                day_index=1,
                focus="全身",
                exercises=[
                    ExerciseItem(
                        exercise_id="barbell_bench_press",
                        name="杠铃卧推",
                        sets=4,
                        reps_min=8,
                        reps_max=10,
                        rest_seconds=90,
                        target_note="保持 60 kg，先把每组做到 10 次再加重",
                    ),
                    ExerciseItem(
                        exercise_id="lateral_raise",
                        name="哑铃侧平举",
                        sets=3,
                        reps_min=12,
                        reps_max=15,
                        rest_seconds=60,
                    ),
                    ExerciseItem(
                        exercise_id="barbell_squat",
                        name="深蹲",
                        sets=4,
                        reps_min=6,
                        reps_max=8,
                        rest_seconds=120,
                    ),
                    ExerciseItem(
                        exercise_id="barbell_row",
                        name="杠铃划船",
                        sets=4,
                        reps_min=8,
                        reps_max=10,
                        rest_seconds=90,
                    ),
                    ExerciseItem(
                        exercise_id="dumbbell_curl",
                        name="哑铃弯举",
                        sets=3,
                        reps_min=10,
                        reps_max=12,
                        rest_seconds=60,
                    ),
                    ExerciseItem(
                        exercise_id="push_up",
                        name="标准俯卧撑",
                        sets=3,
                        reps_min=8,
                        reps_max=10,
                        rest_seconds=60,
                    ),
                    ExerciseItem(
                        exercise_id="pull_up",
                        name="引体向上",
                        sets=3,
                        reps_min=6,
                        reps_max=10,
                        rest_seconds=90,
                    ),
                    ExerciseItem(
                        exercise_id="bodyweight_squat",
                        name="徒手深蹲",
                        sets=3,
                        reps_min=12,
                        reps_max=15,
                        rest_seconds=60,
                    ),
                ],
            )
        ],
    )
    week_logs = [
        {
            "local_date": date(2026, 5, 8),
            "status": "completed",
            "sets_detail": [
                {
                    "exercise_id": "barbell_bench_press",
                    "weight_kg": 60.0,
                    "reps_completed": 10,
                    "hit_target": True,
                },
                {
                    "exercise_id": "lateral_raise",
                    "weight_kg": 5.0,
                    "reps_completed": 15,
                    "hit_target": True,
                },
                # 深蹲：次数落在 [6, 8) 区间（7 次）-> 不加重，写入保持提示
                {
                    "exercise_id": "barbell_squat",
                    "weight_kg": 100.0,
                    "reps_completed": 7,
                    "hit_target": True,
                },
                # 划船：缺少 reps_completed（仅有完成状态）-> 完全不变
                {
                    "exercise_id": "barbell_row",
                    "weight_kg": 70.0,
                    "reps_completed": None,
                    "hit_target": True,
                },
                # 弯举：有一次未达标 -> 不变
                {
                    "exercise_id": "dumbbell_curl",
                    "weight_kg": 12.0,
                    "reps_completed": 12,
                    "hit_target": True,
                },
                {
                    "exercise_id": "dumbbell_curl",
                    "weight_kg": 12.0,
                    "reps_completed": 8,
                    "hit_target": False,
                },
                # 俯卧撑：徒手达到 reps_max=10 -> reps_max + 1
                {
                    "exercise_id": "push_up",
                    "weight_kg": None,
                    "reps_completed": 10,
                    "hit_target": True,
                },
                # 引体向上：徒手次数落在 [6, 10)（8 次）-> 不变
                {
                    "exercise_id": "pull_up",
                    "weight_kg": None,
                    "reps_completed": 8,
                    "hit_target": True,
                },
                # 徒手深蹲：缺少 reps_completed -> 不变
                {
                    "exercise_id": "bodyweight_squat",
                    "weight_kg": None,
                    "reps_completed": None,
                    "hit_target": True,
                },
            ],
        }
    ]
    updated, changes = apply_weekly_progress_to_plan(plan, week_logs, evaluated_date=eval_date)
    ex_map = {ex.exercise_id: ex for ex in updated.weekly_schedule[0].exercises}
    # 达 reps_max 加重并清理旧的保持提示
    assert ex_map["barbell_bench_press"].target_weight_kg == 61.5
    assert ex_map["barbell_bench_press"].target_note is None
    # 5.0 * 1.025 = 5.125 -> 四舍五入 0.5kg 为 5.0 -> 最小递增 +0.5kg 保底为 5.5
    assert ex_map["lateral_raise"].target_weight_kg == 5.5
    # 次数处于 [reps_min, reps_max) -> 不加重且写入保持提示
    assert ex_map["barbell_squat"].target_weight_kg is None
    assert ex_map["barbell_squat"].target_note == "保持 100 kg，先把每组做到 8 次再加重"
    # 缺少 reps_completed -> 重量与备注均不变
    assert ex_map["barbell_row"].target_weight_kg is None
    assert ex_map["barbell_row"].target_note is None
    # 未达标 -> 不变
    assert ex_map["dumbbell_curl"].target_weight_kg is None
    assert ex_map["dumbbell_curl"].target_note is None
    # 徒手达 reps_max -> reps_max +1，reps_min 不变
    assert ex_map["push_up"].reps_min == 8
    assert ex_map["push_up"].reps_max == 11
    assert ex_map["push_up"].base_reps_max == 10
    assert ex_map["push_up"].target_note is None
    # 徒手处于 [reps_min, reps_max) -> 不变
    assert ex_map["pull_up"].reps_max == 10
    assert ex_map["pull_up"].target_note is None
    # 徒手缺少 reps_completed -> 不变
    assert ex_map["bodyweight_squat"].reps_max == 15
    assert ex_map["bodyweight_squat"].target_note is None
    assert len(changes) == 4

    # D. 徒手动作连续渐进至原始 reps_max + 4 上限后，不再递增并写入进阶提示
    bw_plan = updated
    for expected_max in (12, 13, 14):
        current_max = expected_max - 1
        bw_plan, _ = apply_weekly_progress_to_plan(
            bw_plan,
            [
                {
                    "local_date": eval_date,
                    "status": "completed",
                    "sets_detail": [
                        {
                            "exercise_id": "push_up",
                            "reps_completed": current_max,
                            "hit_target": True,
                        }
                    ],
                }
            ],
            evaluated_date=eval_date,
        )
        push_ex = next(
            e for e in bw_plan.weekly_schedule[0].exercises if e.exercise_id == "push_up"
        )
        assert push_ex.reps_max == expected_max
        assert push_ex.target_note is None

    # 第 5 次触发上限（14 + 1 > 10 + 4）：停止递增并写入 target_note
    capped_plan, capped_changes = apply_weekly_progress_to_plan(
        bw_plan,
        [
            {
                "local_date": eval_date,
                "status": "completed",
                "sets_detail": [
                    {
                        "exercise_id": "push_up",
                        "reps_completed": 14,
                        "hit_target": True,
                    }
                ],
            }
        ],
        evaluated_date=eval_date,
    )
    push_capped = next(
        e for e in capped_plan.weekly_schedule[0].exercises if e.exercise_id == "push_up"
    )
    assert push_capped.reps_max == 14
    assert push_capped.reps_min == 8
    assert push_capped.target_note == BODYWEIGHT_ADVANCE_NOTE
    assert any("已达次数上限" in c for c in capped_changes)


# =============================================================================
# 2. 周日 20:00 多时区触发、熔断日顺延、Outbox 与 /cron/heartbeat 共享冷却键与菜单入口
# =============================================================================


async def test_m4a_sunday_2000_multi_tz_safety_skip_and_shared_cooldown(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. 多时区周日 20:00 触发点精确计算
    cache = {
        "feishu_sh": ("Asia/Shanghai", True, False),
        "feishu_la": ("America/Los_Angeles", True, False),
    }
    # 2026-05-10（周日）11:30Z -> 上海 19:30 CST（下一触发点周日 20:00 CST = 12:00Z）
    t_sh = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 5, 10, 11, 30, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t_sh == datetime(2026, 5, 10, 12, 0, tzinfo=UTC)

    # 2026-05-11 02:00Z -> 上海周一 10:00 CST（下一点 12:00 CST = 04:00Z）；
    # LA 周日 19:00 PDT（下一触发点周日 20:00 PDT = 2026-05-11 03:00Z）
    t_la = compute_next_daily_trigger_utc(
        cache,
        datetime(2026, 5, 11, 2, 0, tzinfo=UTC),
        include_monday_pin=False,
        include_proactive=True,
    )
    assert t_la == datetime(2026, 5, 11, 3, 0, tzinfo=UTC)

    # B. Outbox 周日 20:05 推卡片 + 缓存快照 + /api/v1/cron/heartbeat 共享冷却键不重发
    suffix = uuid4().hex[:8]
    open_id = f"ou_m4a_sun_{suffix}"
    user_id = f"feishu_{open_id}"
    blocked_user_id = f"feishu_ou_m4a_blk_{suffix}"
    cron_secret = f"cron_m4a_{suffix}"
    monkeypatch.setattr(settings, "cron_secret", SecretStr(cron_secret))
    sun_2005_utc = datetime(2026, 5, 10, 12, 5, tzinfo=UTC)  # 2026-05-10 周日 20:05 CST
    extra_keys: list[str] = []

    try:
        plan_id = await _seed_user_and_plan(user_id, tz="Asia/Shanghai")
        await _seed_user_and_plan(blocked_user_id, tz="Asia/Shanghai")

        # 为主用户写入 2 次达标训练（使复盘为 actionable progress）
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
                        sets_detail=[
                            {
                                "exercise_id": "barbell_bench_press",
                                "weight_kg": 60.0,
                                "reps": 10,
                                "hit_target": True,
                            }
                        ],
                    )
                )
            # 为熔断用户标记周日安全熔断日
            await mark_safety_blocked_day(
                session,
                user_id=blocked_user_id,
                local_date=date(2026, 5, 10),
                message="胸痛熔断测试",
            )
            await session.commit()

        # 1. 安全熔断日 -> dispatch_weekly_review 静默跳过（不发卡）
        blocked_sent: list[str] = []

        async def _notify_blocked(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            blocked_sent.append(f"{uid}:{etype}")
            return "om_should_not_send"

        async with AsyncSessionLocal() as session:
            blk_evt = await dispatch_weekly_review(
                session,
                user_id=blocked_user_id,
                now_utc=sun_2005_utc,
                notify_fn=_notify_blocked,
            )
            assert blk_evt is None
            assert blocked_sent == []

        # 2. Outbox 调度周日 20:05 CST -> 仅入队并发送主用户的 weekly_review 卡片并缓存快照
        delivered: list[tuple[str, str, dict[str, Any]]] = []

        async def _notify_ok(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            delivered.append((uid, etype, payload))
            msg_id = f"om_wr_outbox_{suffix}"
            extra_keys.append(f"feishu_weekly_review:{msg_id}")
            return msg_id

        worker = OutboxWorker(clock=lambda: sun_2005_utc)
        register_proactive_handlers(worker, notify_fn=_notify_ok)
        enqueued = await worker.enqueue_daily_workbook_jobs(now_utc=sun_2005_utc)
        assert enqueued >= 1

        claim_now = datetime.now(UTC) + timedelta(seconds=1)
        while await worker.process_one(now=claim_now):
            pass

        weekly_deliveries = [d for d in delivered if d[0] == user_id and d[1] == "weekly_review"]
        assert len(weekly_deliveries) == 1
        assert weekly_deliveries[0][2]["progression_action"] == "progress"
        assert weekly_deliveries[0][2]["actionable"] is True

        # 校验缓存写入了 feishu_weekly_review:{msg_id}
        async with AsyncSessionLocal() as session:
            cached = await get_idempotent_response(
                session, f"feishu_weekly_review:om_wr_outbox_{suffix}"
            )
            assert cached is not None
            assert cached["progression_action"] == "progress"

        # 3. 紧接着通过 /api/v1/cron/heartbeat 在 20:10 CST 触发 -> 命中共享冷却键，不重发
        hb_resp = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={
                "now_utc": "2026-05-10T12:10:00Z",
                "user_ids": [user_id],
            },
            headers={"X-Cron-Secret": cron_secret},
        )
        assert hb_resp.status_code == 200
        hb_data = hb_resp.json()
        assert any(
            evt["event_type"] == "weekly_review"
            and evt["sent"] is False
            and evt["reason"] == "cooldown"
            for evt in hb_data["events"]
        )

        # 4. 自定义菜单 menu_weekly_review -> 立即生成真实周复盘卡片（含四个模块）
        adapter = _FakeFeishuAdapter(owner_open_id=open_id)
        menu_card = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_weekly_review",
            event_id=f"evt_menu_wr_{suffix}",
        )
        assert menu_card is not None
        assert "周日复盘" in menu_card.title
        assert "1. 本周完成情况" in menu_card.markdown_body
        assert "3. 精记率与热量门控" in menu_card.markdown_body
        extra_keys.append(f"feishu_menu:evt_menu_wr_{suffix}")
        for _, _, sent_mid in adapter.sent_cards:
            extra_keys.append(f"feishu_weekly_review:{sent_mid}")
    finally:
        await _cleanup_m4a_user(user_id, extra_idem_keys=extra_keys)
        await _cleanup_m4a_user(blocked_user_id)


# =============================================================================
# 3. 周复盘卡片：有建议附「采纳/暂不」空 payload，纯信息无按钮，未调原因如实展示
# =============================================================================


def test_m4a_weekly_review_card_actionable_vs_info_only_and_unadjusted_reasons() -> None:
    profile = _sample_profile()
    policy, _ = build_goal_policy(profile)

    # A. maintain 且未通过门控 -> 纯信息卡片，绝不带采纳/暂不按钮，如实展示未调原因
    info_res = evaluate_weekly_adaptation(
        evaluated_date=date(2026, 5, 10),
        profile=profile,
        policy=policy,
        current_tdee_target=2000.0,
        bmr=1650.0,
        history_days=5,
        biometric_logs=[],
        diet_logs=[],
        workout_logs=[],
    )
    assert info_res.progression_action == "maintain"
    assert info_res.tdee_adjusted is False
    info_snap = serialize_weekly_review_snapshot(info_res)
    assert info_snap["actionable"] is False

    info_card = build_proactive_card("weekly_review", "fallback", payload=info_snap)
    assert info_card.actions == []
    assert "建档运行天数不足" in info_card.markdown_body
    assert "有效体重记录不足" in info_card.markdown_body
    assert "精细饮食记录率不足" in info_card.markdown_body

    # B. progress（即使 TDEE 未调）-> 有建议，带采纳/暂不按钮且 payload 为空 {}
    prog_res = evaluate_weekly_adaptation(
        evaluated_date=date(2026, 5, 10),
        profile=profile,
        policy=policy,
        current_tdee_target=2000.0,
        bmr=1650.0,
        history_days=5,
        biometric_logs=[],
        diet_logs=[],
        workout_logs=[
            {"local_date": date(2026, 5, 6), "status": "completed", "rpe_score": 7},
            {"local_date": date(2026, 5, 8), "status": "completed", "rpe_score": 7},
        ],
    )
    prog_card = build_weekly_review_card(serialize_weekly_review_snapshot(prog_res))
    assert [a.action_id for a in prog_card.actions] == ["weekly_adopt", "weekly_dismiss"]
    assert all(a.payload == {} for a in prog_card.actions)

    # C. diet_break -> 显式注明「需要手动执行」并附按钮
    db_res = evaluate_weekly_adaptation(
        evaluated_date=date(2026, 5, 10),
        profile=profile,
        policy=policy,
        current_tdee_target=1900.0,
        bmr=1650.0,
        history_days=70,
        biometric_logs=[],
        diet_logs=[],
        workout_logs=[
            {"local_date": date(2026, 5, 6), "status": "completed", "rpe_score": 9},
            {"local_date": date(2026, 5, 8), "status": "completed", "rpe_score": 9},
        ],
        consecutive_deficit_weeks=9,
    )
    assert db_res.progression_action == "diet_break"
    db_card = build_weekly_review_card(serialize_weekly_review_snapshot(db_res))
    assert "需要手动执行" in db_card.markdown_body
    assert [a.action_id for a in db_card.actions] == ["weekly_adopt", "weekly_dismiss"]


# =============================================================================
# 4. 一键采纳：TDEE 调整 + progress 落盘、Outbox 投影、训练本/日历写入、幂等与过期校验
# =============================================================================


async def test_m4a_adopt_tdee_progress_outbox_projections_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)
    monkeypatch.setattr(settings, "feishu_pin_enabled", True)

    suffix = uuid4().hex[:8]
    open_id = f"ou_m4a_adopt_{suffix}"
    user_id = f"feishu_{open_id}"
    eval_date = date.today()
    msg_id = f"om_m4a_adopt_{suffix}"
    expired_msg_id = f"om_m4a_exp_{suffix}"
    extra_keys = [
        f"feishu_weekly_review:{msg_id}",
        f"feishu_card_action:{msg_id}",
        f"feishu_weekly_review:{expired_msg_id}",
        f"feishu_card_action:{expired_msg_id}",
    ]

    try:
        plan_id = await _seed_user_and_plan(
            user_id,
            tz="Asia/Shanghai",
            tdee_target=2000.0,
            bmr=1650.0,
            created_days_ago=21,
        )

        # 写入 14 天不掉称体重（触发减脂 TDEE 下调 150 kcal）、7 天精细饮食、2 次达标训练
        async with AsyncSessionLocal() as session:
            for offset in range(14):
                d = eval_date - timedelta(days=13 - offset)
                session.add(
                    BiometricLog(
                        id=f"bio_{uuid4().hex[:10]}",
                        user_id=user_id,
                        local_date=d,
                        source="manual_checkin",
                        weight_kg=Decimal("75.00"),
                    )
                )
            for offset in range(6):
                d = eval_date - timedelta(days=offset)
                session.add(
                    DietLog(
                        id=f"dlog_{uuid4().hex[:10]}",
                        user_id=user_id,
                        local_date=d,
                        meal_type="lunch",
                        logging_precision="fine",
                        calories=Decimal("2000.0"),
                        protein_g=Decimal("140.0"),
                        carbs_g=Decimal("200.0"),
                        fat_g=Decimal("60.0"),
                        foods_json=[],
                        client_request_id=f"req_{uuid4().hex[:10]}",
                    )
                )
            for offset in (2, 4):
                d = eval_date - timedelta(days=offset)
                session.add(
                    WorkoutLog(
                        id=f"wlog_{uuid4().hex[:10]}",
                        user_id=user_id,
                        plan_id=plan_id,
                        day_index=d.isoweekday(),
                        local_date=d,
                        status="completed",
                        rpe_score=7,
                        sets_detail=[
                            {
                                "exercise_id": "barbell_bench_press",
                                "weight_kg": 60.0,
                                "reps_completed": 10,
                                "hit_target": True,
                            },
                            {
                                "exercise_id": "push_up",
                                "weight_kg": None,
                                "reps_completed": 10,
                                "hit_target": True,
                            },
                        ],
                    )
                )
            await session.commit()

        # 触发 dispatch_weekly_review 缓存快照到 msg_id
        async def _notify_capture(uid: str, etype: str, msg: str, payload: dict[str, Any]) -> str:
            return msg_id

        now_noon_utc = datetime(eval_date.year, eval_date.month, eval_date.day, 4, 0, tzinfo=UTC)
        async with AsyncSessionLocal() as session:
            evt = await dispatch_weekly_review(
                session,
                user_id=user_id,
                now_utc=now_noon_utc,
                notify_fn=_notify_capture,
            )
            assert evt is not None and evt.sent is True

        # 点击「采纳」按钮
        adapter = _FakeFeishuAdapter(owner_open_id=open_id)
        confirm_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_id,
            action_id="weekly_adopt",
            value={},
        )
        assert confirm_card is not None
        assert "已采纳周复盘建议" in confirm_card.title
        assert "1850" in confirm_card.markdown_body
        assert "61.5 kg" in confirm_card.markdown_body

        # 校验数据库 plan_version + 1、tdee_target、workout_plan 及 Outbox 投影任务
        async with AsyncSessionLocal() as session:
            plan = await get_active_plan(session, user_id)
            assert plan is not None
            assert plan.id == plan_id
            assert plan.plan_version == 2
            assert float(plan.tdee_target or 0) == 1850.0
            assert float((plan.diet_plan or {}).get("target_calories", 0)) == 1850.0

            wp = WorkoutPlan.model_validate(plan.workout_plan)
            bench = wp.weekly_schedule[0].exercises[0]
            push = wp.weekly_schedule[0].exercises[1]
            assert bench.target_weight_kg == 61.5
            assert push.reps_min == 8 and push.reps_max == 11

            jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{user_id}"))
                    )
                )
                .scalars()
                .all()
            )
            job_types = {j.job_type for j in jobs}
            assert {"workbook_sync_plan", "calendar_sync_plan"} <= job_types
            assert "pin_refresh" not in job_types

        # 校验多维表格「目标重量或RPE」与飞书日历日程描述
        fake_bitable = _FakeBitableClient()
        wb_projector = WorkbookProjector(fake_bitable)  # type: ignore[arg-type]
        fake_cal = _FakeCalendarClient()
        cal_projector = CalendarProjector(fake_cal)  # type: ignore[arg-type]
        async with AsyncSessionLocal() as session:
            await wb_projector.sync_plan(session, user_id, today_override=eval_date)
            await cal_projector.sync_plan(session, user_id, today_override=eval_date)

        all_wb_rows = [
            fields
            for bucket in fake_bitable.records.values()
            for fields in bucket.values()
            if fields.get("动作") == "杠铃卧推"
        ]
        assert all_wb_rows
        assert all(row.get("目标重量或RPE") == "61.5 kg" for row in all_wb_rows)
        assert fake_cal.events
        assert any("目标 61.5 kg" in ev.description for ev in fake_cal.events.values())

        # 重复点击「采纳」幂等返回 None，plan_version 不再递增
        dup = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_id,
            action_id="weekly_adopt",
            value={},
        )
        assert dup is None
        async with AsyncSessionLocal() as session:
            plan_after_dup = await get_active_plan(session, user_id)
            assert plan_after_dup is not None and plan_after_dup.plan_version == 2

        # 超过 7 天过期复盘 -> 不改计划并提示已过期
        expired_snap = {
            "evaluated_date": (eval_date - timedelta(days=8)).isoformat(),
            "progression_action": "progress",
            "tdee_adjusted": True,
            "previous_tdee_target": 1850.0,
            "new_tdee_target": 1700.0,
            "actionable": True,
        }
        async with AsyncSessionLocal() as session:
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_weekly_review:{expired_msg_id}",
                event_type="feishu_weekly_review",
                snapshot=expired_snap,
            )
            await session.commit()

        exp_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=expired_msg_id,
            action_id="weekly_adopt",
            value={},
        )
        assert exp_card is not None
        assert "该复盘建议已过期，请等下周复盘" in exp_card.markdown_body
        async with AsyncSessionLocal() as session:
            plan_after_exp = await get_active_plan(session, user_id)
            assert plan_after_exp is not None
            assert plan_after_exp.plan_version == 2
            assert float(plan_after_exp.tdee_target or 0) == 1850.0
    finally:
        await _cleanup_m4a_user(user_id, extra_idem_keys=extra_keys)


# =============================================================================
# 5. Deload 写入下周覆盖不动周模板、Diet Break 不改热量、暂不按钮保留当前计划
# =============================================================================


async def test_m4a_adopt_deload_diet_break_and_dismiss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)

    suffix = uuid4().hex[:8]
    open_id = f"ou_m4a_deload_{suffix}"
    user_id = f"feishu_{open_id}"
    eval_sunday = date(2026, 5, 10)  # 周日 -> 下周训练日为 05-11 / 05-13 / 05-15
    msg_deload = f"om_m4a_deload_{suffix}"
    msg_db = f"om_m4a_db_{suffix}"
    msg_dismiss = f"om_m4a_dis_{suffix}"
    extra_keys = [
        f"feishu_weekly_review:{msg_deload}",
        f"feishu_card_action:{msg_deload}",
        f"feishu_weekly_review:{msg_db}",
        f"feishu_card_action:{msg_db}",
        f"feishu_card_action:{msg_dismiss}",
    ]

    try:
        plan_id = await _seed_user_and_plan(user_id, tz="Asia/Shanghai", tdee_target=2000.0)

        # A. Deload 采纳：写下周 Mon/Wed/Fri 覆盖（source='weekly_deload'），不动周模板
        deload_snap = {
            "evaluated_date": eval_sunday.isoformat(),
            "progression_action": "deload",
            "tdee_adjusted": False,
            "previous_tdee_target": 2000.0,
            "new_tdee_target": 2000.0,
            "actionable": True,
        }
        async with AsyncSessionLocal() as session:
            outcome = await adopt_weekly_review_service(
                session,
                user_id=user_id,
                review_snapshot=deload_snap,
                today_override=eval_sunday,
            )
            await session.commit()

        assert outcome.applied is True
        assert outcome.plan_version_bumped is False
        assert outcome.deload_dates == ("2026-05-11", "2026-05-13", "2026-05-15")

        async with AsyncSessionLocal() as session:
            plan = await get_active_plan(session, user_id)
            assert plan is not None and plan.plan_version == 1
            # 周模板组数未被污染（仍为 4 组）
            wp = WorkoutPlan.model_validate(plan.workout_plan)
            assert wp.weekly_schedule[0].exercises[0].sets == 4

            for d_str in ("2026-05-11", "2026-05-13", "2026-05-15"):
                ovr = await get_daily_session_override(session, user_id, date.fromisoformat(d_str))
                assert ovr is not None
                assert ovr.mode == "deload"
                assert ovr.source == "weekly_deload"
                adj = DailyWorkout.model_validate(ovr.adjusted_day)
                assert adj.exercises[0].sets == 3  # 4 * 0.75 = 3

            # 同步训练本：下周减载日「调整原因」为「周复盘减载周」，再下一周回落原周模板
            fake_bitable = _FakeBitableClient()
            wb_projector = WorkbookProjector(fake_bitable)  # type: ignore[arg-type]
            await wb_projector.sync_plan(session, user_id, today_override=eval_sunday)

        bench_rows = [
            fields
            for bucket in fake_bitable.records.values()
            for fields in bucket.values()
            if fields.get("动作") == "杠铃卧推"
        ]
        assert any(
            r.get("调整原因") == "周复盘减载周" and r.get("目标组数×次数") == "3×8-10"
            for r in bench_rows
        )
        assert any(
            r.get("调整原因") == "" and r.get("目标组数×次数") == "4×8-10" for r in bench_rows
        )

        # B. Diet Break 采纳：不修改热量也不升版本，卡片说明需要手动执行
        db_snap = {
            "evaluated_date": date.today().isoformat(),
            "progression_action": "diet_break",
            "tdee_adjusted": True,
            "previous_tdee_target": 2000.0,
            "new_tdee_target": 2350.0,
            "actionable": True,
        }
        async with AsyncSessionLocal() as session:
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_weekly_review:{msg_db}",
                event_type="feishu_weekly_review",
                snapshot=db_snap,
            )
            await session.commit()

        adapter = _FakeFeishuAdapter(owner_open_id=open_id)
        db_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_db,
            action_id="weekly_adopt",
            value={},
        )
        assert db_card is not None
        assert "Diet Break 需要手动执行" in db_card.markdown_body
        assert "未自动修改你的每日热量目标" in db_card.markdown_body

        async with AsyncSessionLocal() as session:
            plan_after_db = await get_active_plan(session, user_id)
            assert plan_after_db is not None
            assert plan_after_db.id == plan_id
            assert plan_after_db.plan_version == 1
            assert float(plan_after_db.tdee_target or 0) == 2000.0
            assert float((plan_after_db.diet_plan or {}).get("target_calories", 0)) == 2000.0

        # C. 点击「暂不」-> 原地 Patch「已保留当前计划」，重复点击幂等
        dis_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=msg_dismiss,
            action_id="weekly_dismiss",
            value={},
        )
        assert dis_card is not None and "已保留当前计划" in dis_card.title
        assert (
            await adapter.handle_card_action_async(
                open_id=open_id,
                open_message_id=msg_dismiss,
                action_id="weekly_dismiss",
                value={},
            )
            is None
        )
    finally:
        await _cleanup_m4a_user(user_id, extra_idem_keys=extra_keys)


# =============================================================================
# 6. §4 同 plan_id 递增 plan_version 时未来覆盖重算（今日不动、weekly_deload 不动）
# =============================================================================


async def test_m4a_section4_future_override_recompute_on_progress_adopt() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_m4a_s4_{suffix}"
    today = date(2026, 5, 11)  # 周一
    eval_date = date(2026, 5, 10)  # 周日复盘，次日周一采纳
    future_user_date = date(2026, 5, 13)  # 周三：未来非 weekly_deload 覆盖
    future_weekly_deload_date = date(2026, 5, 15)  # 周五：未来 weekly_deload 覆盖

    try:
        plan_id = await _seed_user_and_plan(user_id, tz="Asia/Shanghai", weekdays=(1, 3, 5))

        async with AsyncSessionLocal() as session:
            plan = await get_active_plan(session, user_id)
            assert plan is not None
            wp = WorkoutPlan.model_validate(plan.workout_plan)
            mon_day = next(d for d in wp.weekly_schedule if d.day_index == 1)
            wed_day = next(d for d in wp.weekly_schedule if d.day_index == 3)
            fri_day = next(d for d in wp.weekly_schedule if d.day_index == 5)

            # 1. 今日覆盖（local_date == today）-> 不应被重算
            await upsert_daily_session_override(
                session,
                user_id=user_id,
                local_date=today,
                plan_id=plan_id,
                plan_version=1,
                mode="deload",
                original_day=mon_day,
                adjusted_day=build_deload_day(mon_day),
                source="readiness_auto",
                start_time="18:00",
                update_start_time=True,
            )
            # 2. 未来普通覆盖（local_date > today, source='user_button'）-> 必须按新模板重算
            await upsert_daily_session_override(
                session,
                user_id=user_id,
                local_date=future_user_date,
                plan_id=plan_id,
                plan_version=1,
                mode="deload",
                original_day=wed_day,
                adjusted_day=build_deload_day(wed_day),
                source="user_button",
                start_time="20:00",
                update_start_time=True,
            )
            # 3. 未来周复盘减载覆盖（source='weekly_deload'）-> 保持不动
            await upsert_daily_session_override(
                session,
                user_id=user_id,
                local_date=future_weekly_deload_date,
                plan_id=plan_id,
                plan_version=1,
                mode="deload",
                original_day=fri_day,
                adjusted_day=build_deload_day(fri_day),
                source="weekly_deload",
            )
            # 写入本周达标训练日志（卧推 80 kg 达标 -> 新目标 82.0 kg）
            session.add(
                WorkoutLog(
                    id=f"wlog_{uuid4().hex[:10]}",
                    user_id=user_id,
                    plan_id=plan_id,
                    day_index=5,
                    local_date=date(2026, 5, 8),
                    status="completed",
                    rpe_score=7,
                    sets_detail=[
                        {
                            "exercise_id": "barbell_bench_press",
                            "weight_kg": 80.0,
                            "reps_completed": 10,
                            "hit_target": True,
                        }
                    ],
                )
            )
            await session.commit()

        # 执行 progress 采纳（同 plan_id 递增 plan_version 1 -> 2）
        async with AsyncSessionLocal() as session:
            outcome = await adopt_weekly_review_service(
                session,
                user_id=user_id,
                review_snapshot={
                    "evaluated_date": eval_date.isoformat(),
                    "progression_action": "progress",
                    "tdee_adjusted": False,
                    "actionable": True,
                },
                today_override=today,
            )
            await session.commit()

        assert outcome.applied is True
        assert outcome.plan_version_bumped is True
        assert outcome.new_plan_version == 2
        assert outcome.recomputed_overrides == 1

        async with AsyncSessionLocal() as session:
            ovr_today = await get_daily_session_override(session, user_id, today)
            ovr_wed = await get_daily_session_override(session, user_id, future_user_date)
            ovr_fri = await get_daily_session_override(session, user_id, future_weekly_deload_date)

            assert ovr_today is not None
            assert ovr_today.plan_version == 1
            assert (
                DailyWorkout.model_validate(ovr_today.adjusted_day).exercises[0].target_weight_kg
                is None
            )

            assert ovr_wed is not None
            assert ovr_wed.plan_version == 2
            assert ovr_wed.mode == "deload"
            assert ovr_wed.source == "user_button"
            assert ovr_wed.start_time == "20:00"
            wed_adj = DailyWorkout.model_validate(ovr_wed.adjusted_day)
            assert wed_adj.exercises[0].sets == 3  # 仍按 deload 降载 25%
            assert wed_adj.exercises[0].target_weight_kg == 82.0  # 基于新模板重算

            assert ovr_fri is not None
            assert ovr_fri.plan_version == 1
            assert ovr_fri.source == "weekly_deload"
            assert (
                DailyWorkout.model_validate(ovr_fri.adjusted_day).exercises[0].target_weight_kg
                is None
            )

            # 清理查询验证：覆盖总数仍为 3，未产生冗余行
            rows = list(
                (
                    await session.execute(
                        select(DailySessionOverride).where(DailySessionOverride.user_id == user_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 3
    finally:
        await _cleanup_m4a_user(user_id)
