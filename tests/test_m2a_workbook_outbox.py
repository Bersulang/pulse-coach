import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter, render_feishu_card
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    DietLog,
    EventIdempotencyLog,
    FeishuWorkbook,
    ProjectionMap,
    User,
)
from app.core.repository import (
    ensure_user,
    insert_diet_log,
    update_active_plan_with_optimistic_lock,
    upsert_biometric_log,
    upsert_feishu_workbook,
    upsert_projection_map,
    upsert_user_profile,
)
from app.projections.bitable_client import (
    MAX_BITABLE_BATCH_SIZE,
    BitableAppInfo,
    BitableFieldSpec,
    BitableRecord,
    BitableViewSpec,
)
from app.projections.outbox import OutboxWorker, enqueue_projection
from app.projections.workbook import (
    TARGET_DIET,
    TARGET_WORKOUT,
    WORKBOOK_ROW_WARN_THRESHOLD,
    WorkbookProjector,
    date_to_bitable_ms,
    make_batch_client_token,
    parse_bitable_date,
    register_workbook_handlers,
)
from app.schemas.diet import MealFoodEstimate
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.schemas.telemetry import BiometricInput
from app.tools.metabolism import build_goal_policy


class _FakeBitableClient:
    """零网络依赖的内存多维表格测试替身，内置同 app_token 并发写入检测与故障注入。"""

    def __init__(self, *, write_delay: float = 0.0) -> None:
        self.write_delay = write_delay
        self._active_writes: dict[str, int] = {}
        self.apps: dict[str, BitableAppInfo] = {}
        self.tables: dict[tuple[str, str], dict[str, Any]] = {}
        self.views: dict[tuple[str, str], list[BitableViewSpec]] = {}
        self.collaborators: list[tuple[str, str, str]] = []
        self.records: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

        self.create_app_calls = 0
        self.create_table_calls = 0
        self.create_view_calls = 0
        self.collaborator_calls = 0
        self.deleted_tables: list[tuple[str, str]] = []
        self.delete_batch_sizes: list[int] = []
        self.create_batch_sizes: list[int] = []
        self.update_batch_sizes: list[int] = []

        self.fail_on_table_call: int | None = None
        self.fail_on_collaborator: bool = False
        self.fail_on_create_batch: int | None = None
        self.fail_on_update: bool = False
        self._create_call_count = 0
        self._client_tokens: dict[tuple[str, str, str], list[str]] = {}
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    async def _enter_write(self, app_token: str) -> None:
        in_flight = self._active_writes.get(app_token, 0)
        if in_flight > 0:
            raise AssertionError(f"检测到同一 app_token({app_token}) 发生并发写入！")
        self._active_writes[app_token] = in_flight + 1
        if self.write_delay > 0:
            await asyncio.sleep(self.write_delay)

    def _exit_write(self, app_token: str) -> None:
        self._active_writes[app_token] = max(0, self._active_writes.get(app_token, 1) - 1)

    async def create_app(
        self,
        name: str,
        *,
        time_zone: str = "Asia/Shanghai",
    ) -> BitableAppInfo:
        self.create_app_calls += 1
        token = self._next_id("bascn")
        # 与真实飞书一致：新建多维表格会自动附带一张默认数据表和 10 行空白记录
        default_tid = self._next_id("tbl_default")
        self.tables[(token, default_tid)] = {"name": "数据表", "fields": []}
        self.records[(token, default_tid)] = {
            self._next_id("rec_blank"): {} for _ in range(10)
        }
        self.views[(token, default_tid)] = []
        info = BitableAppInfo(
            app_token=token,
            url=f"https://feishu.cn/base/{token}",
            default_table_id=default_tid,
        )
        self.apps[token] = info
        return info

    async def delete_table(self, app_token: str, table_id: str) -> None:
        await self._enter_write(app_token)
        try:
            self.deleted_tables.append((app_token, table_id))
            self.tables.pop((app_token, table_id), None)
            self.records.pop((app_token, table_id), None)
            self.views.pop((app_token, table_id), None)
        finally:
            self._exit_write(app_token)

    async def create_table(
        self,
        app_token: str,
        name: str,
        fields: list[BitableFieldSpec],
        *,
        default_view_name: str = "全部记录",
    ) -> str:
        await self._enter_write(app_token)
        try:
            self.create_table_calls += 1
            if (
                self.fail_on_table_call is not None
                and self.create_table_calls == self.fail_on_table_call
            ):
                raise RuntimeError("模拟建表步骤临时失败")
            tid = self._next_id("tbl")
            self.tables[(app_token, tid)] = {"name": name, "fields": list(fields)}
            self.records[(app_token, tid)] = {}
            self.views[(app_token, tid)] = []
            return tid
        finally:
            self._exit_write(app_token)

    async def create_view(
        self,
        app_token: str,
        table_id: str,
        view: BitableViewSpec,
    ) -> str:
        await self._enter_write(app_token)
        try:
            self.create_view_calls += 1
            vid = self._next_id("vew")
            self.views.setdefault((app_token, table_id), []).append(view)
            return vid
        finally:
            self._exit_write(app_token)

    async def add_collaborator(
        self,
        app_token: str,
        open_id: str,
        *,
        perm: str = "full_access",
    ) -> None:
        await self._enter_write(app_token)
        try:
            self.collaborator_calls += 1
            if self.fail_on_collaborator:
                raise RuntimeError("模拟添加协作者接口超时")
            self.collaborators.append((app_token, open_id, perm))
        finally:
            self._exit_write(app_token)

    async def batch_create_records(
        self,
        app_token: str,
        table_id: str,
        records: list[dict[str, Any]],
        *,
        client_token: str | None = None,
    ) -> list[str]:
        assert len(records) <= MAX_BITABLE_BATCH_SIZE
        await self._enter_write(app_token)
        try:
            self._create_call_count += 1
            if (
                self.fail_on_create_batch is not None
                and self._create_call_count == self.fail_on_create_batch
            ):
                raise RuntimeError("模拟第 N 批批量创建失败")
            if client_token:
                # 与真实飞书一致：client_token 必须是 UUIDv4 格式，否则报 1254037
                try:
                    parsed_token = UUID(client_token)
                except ValueError:
                    parsed_token = None
                if parsed_token is None or parsed_token.version != 4:
                    raise RuntimeError(
                        "批量新增多维表格记录失败: code=1254037 msg=Invalid client token"
                    )
                tok_key = (app_token, table_id, client_token)
                if tok_key in self._client_tokens:
                    return list(self._client_tokens[tok_key])
            self.create_batch_sizes.append(len(records))
            store = self.records.setdefault((app_token, table_id), {})
            created: list[str] = []
            for row in records:
                rid = self._next_id("rec")
                store[rid] = dict(row)
                created.append(rid)
            if client_token:
                self._client_tokens[(app_token, table_id, client_token)] = list(created)
            return created
        finally:
            self._exit_write(app_token)

    async def batch_update_records(
        self,
        app_token: str,
        table_id: str,
        records: list[BitableRecord],
    ) -> None:
        assert len(records) <= MAX_BITABLE_BATCH_SIZE
        await self._enter_write(app_token)
        try:
            if self.fail_on_update:
                raise RuntimeError("模拟批量更新步骤临时失败")
            self.update_batch_sizes.append(len(records))
            store = self.records.setdefault((app_token, table_id), {})
            for rec in records:
                existing = store.setdefault(rec.record_id, {})
                existing.update(rec.fields)
        finally:
            self._exit_write(app_token)

    async def batch_delete_records(
        self,
        app_token: str,
        table_id: str,
        record_ids: list[str],
    ) -> None:
        assert len(record_ids) <= MAX_BITABLE_BATCH_SIZE
        await self._enter_write(app_token)
        try:
            self.delete_batch_sizes.append(len(record_ids))
            store = self.records.setdefault((app_token, table_id), {})
            for rid in record_ids:
                store.pop(rid, None)
        finally:
            self._exit_write(app_token)

    async def list_records(
        self,
        app_token: str,
        table_id: str,
        *,
        filter_expr: str | None = None,
    ) -> list[BitableRecord]:
        store = self.records.get((app_token, table_id), {})
        return [BitableRecord(record_id=rid, fields=dict(f)) for rid, f in store.items()]


def _sample_profile() -> UserProfile:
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
        timezone="Asia/Shanghai",
    )


def _sample_workout_plan(
    *,
    weekdays: tuple[int, ...] = (1, 3, 5),
    sets: int = 3,
) -> WorkoutPlan:
    return WorkoutPlan(
        summary="减脂抗阻三分化",
        weekly_schedule=[
            DailyWorkout(
                day_index=d,
                focus=f"Day {d} 抗阻训练",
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


async def _seed_feishu_user_and_plan(
    user_id: str,
    *,
    weekdays: tuple[int, ...] = (1, 3, 5),
    sets: int = 3,
    plan_version: int = 1,
) -> str:
    profile = _sample_profile()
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
    plan_id = f"pln_m2a_{uuid4().hex[:10]}"
    async with AsyncSessionLocal() as session:
        await ensure_user(session, user_id)
        await upsert_user_profile(session, user_id, profile)
        session.add(
            ActivePlan(
                id=plan_id,
                user_id=user_id,
                thread_id=f"thr_m2a_{uuid4().hex[:8]}",
                status="active",
                plan_version=plan_version,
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


async def _cleanup_m2a_user(
    user_id: str,
    *,
    extra_dedupe_prefixes: list[str] | None = None,
) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(AsyncJob).where(
                AsyncJob.dedupe_key.like(f"%:{user_id}%")
                | AsyncJob.dedupe_key.like(f"%:{user_id}:%")
            )
        )
        for prefix in extra_dedupe_prefixes or []:
            await session.execute(delete(AsyncJob).where(AsyncJob.dedupe_key.like(f"{prefix}%")))
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.like(f"outbox_daily_%:{user_id}:%")
            )
        )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


# =============================================================================
# 1. Outbox 同事务回滚、dedupe_key 合并与开关/非飞书用户隔离
# =============================================================================


async def test_m2a_outbox_same_transaction_rollback_dedupe_and_feature_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    feishu_uid = f"feishu_ou_tx_{suffix}"
    web_uid = f"usr_web_{suffix}"
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)

    try:
        plan_id = await _seed_feishu_user_and_plan(feishu_uid)

        # 1. 同事务回滚：业务写入回滚后，Outbox 任务也不得存在
        async with AsyncSessionLocal() as session:
            await insert_diet_log(
                session,
                user_id=feishu_uid,
                local_date=date(2026, 5, 4),
                meal_type="lunch",
                logging_precision="fine",
                calories=500.0,
                protein_g=40.0,
                carbs_g=50.0,
                fat_g=12.0,
                items=[
                    MealFoodEstimate(
                        food_id="chicken_breast",
                        name="鸡胸肉",
                        grams=150.0,
                        calories=200.0,
                        protein_g=35.0,
                        carbs_g=0.0,
                        fat_g=3.0,
                    )
                ],
                client_request_id=f"req_rb_{suffix}",
            )
            await session.rollback()

        async with AsyncSessionLocal() as session:
            jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(
                            AsyncJob.dedupe_key.like(f"workbook_upsert_diet:{feishu_uid}:%")
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert jobs == []

        # 2. 同一实体多次变更只保留 1 个 pending 任务（重置 attempts=0）
        async with AsyncSessionLocal() as session:
            v2 = await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=feishu_uid,
                expected_version=1,
                tdee_target=1950.0,
            )
            assert v2 == 2
            await session.commit()

        async with AsyncSessionLocal() as session:
            v3 = await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=feishu_uid,
                expected_version=2,
                tdee_target=1900.0,
            )
            assert v3 == 3
            await session.commit()

        async with AsyncSessionLocal() as session:
            plan_jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(
                            AsyncJob.dedupe_key == f"workbook_sync_plan:{feishu_uid}"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(plan_jobs) == 1
            assert plan_jobs[0].status == "pending"
            assert plan_jobs[0].attempts == 0

        # 3. 非飞书用户不入队
        async with AsyncSessionLocal() as session:
            await ensure_user(session, web_uid)
            await upsert_biometric_log(
                session,
                user_id=web_uid,
                local_date=date(2026, 5, 4),
                data=BiometricInput(sleep_hours=7.5, weight_kg=74.0),
                readiness_score=82,
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            web_jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{web_uid}%"))
                    )
                )
                .scalars()
                .all()
            )
            assert web_jobs == []

        # 4. 开关关闭时飞书用户也不入队
        monkeypatch.setattr(settings, "feishu_workbook_enabled", False)
        async with AsyncSessionLocal() as session:
            await upsert_biometric_log(
                session,
                user_id=feishu_uid,
                local_date=date(2026, 5, 5),
                data=BiometricInput(sleep_hours=7.2),
                readiness_score=78,
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            disabled_jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(
                            AsyncJob.dedupe_key == f"workbook_upsert_body:{feishu_uid}:2026-05-05"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert disabled_jobs == []
    finally:
        await _cleanup_m2a_user(feishu_uid)
        await _cleanup_m2a_user(web_uid)


# =============================================================================
# 2. Worker：指数退避 + failed 终态 + 密钥脱敏 + 超时 running 回收 + 同 app_token 串行写
# =============================================================================


async def test_m2a_worker_backoff_sanitized_error_stale_reclaim_and_app_lock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_wk_{suffix}"
    fail_key = f"test_fail_job:{user_id}"
    stale_key = f"test_stale_job:{user_id}"
    secret_dsn = "postgresql://u:top_secret_pw@db.internal:5432/prod Bearer sk_live_999888777"

    try:
        # 1. 失败指数退避 -> 超过 max_attempts 置 failed -> last_error 脱敏不含密钥
        async with AsyncSessionLocal() as session:
            await enqueue_projection(
                session,
                job_type="test_always_fail",
                entity_ref={"user_id": user_id},
                dedupe_key=fail_key,
            )
            await session.commit()

        async def _always_fail(session: Any, payload: dict[str, Any]) -> None:
            raise RuntimeError(f"upstream error api_key=my_api_secret {secret_dsn}")

        worker = OutboxWorker(
            handlers={"test_always_fail": _always_fail},
            max_attempts=3,
            base_backoff_seconds=10,
            lock_timeout_seconds=60,
            enable_daily_scheduler=False,
        )

        t0 = datetime.now(UTC) + timedelta(seconds=1)
        assert await worker.process_one(now=t0) is True
        async with AsyncSessionLocal() as session:
            job = (
                await session.execute(select(AsyncJob).where(AsyncJob.dedupe_key == fail_key))
            ).scalar_one()
            assert job.status == "pending"
            assert job.attempts == 1
            assert job.run_after == t0 + timedelta(seconds=10)
            assert job.last_error is not None
            assert "top_secret_pw" not in job.last_error
            assert "my_api_secret" not in job.last_error
            assert "sk_live_999888777" not in job.last_error

        # 第 2 次退避 20s
        t1 = t0 + timedelta(seconds=11)
        assert await worker.process_one(now=t1) is True
        async with AsyncSessionLocal() as session:
            job = (
                await session.execute(select(AsyncJob).where(AsyncJob.dedupe_key == fail_key))
            ).scalar_one()
            assert job.status == "pending"
            assert job.attempts == 2
            assert job.run_after == t1 + timedelta(seconds=20)

        # 第 3 次耗尽上限 -> failed + error 日志
        t2 = t1 + timedelta(seconds=25)
        with caplog.at_level(logging.ERROR):
            assert await worker.process_one(now=t2) is True
        async with AsyncSessionLocal() as session:
            job = (
                await session.execute(select(AsyncJob).where(AsyncJob.dedupe_key == fail_key))
            ).scalar_one()
            assert job.status == "failed"
            assert job.attempts == 3

        # 2. locked_at 超时的 running 任务会被重新领取并成功完成
        reclaimed_flag = False

        async def _stale_ok(session: Any, payload: dict[str, Any]) -> None:
            nonlocal reclaimed_flag
            reclaimed_flag = True

        worker.register_handler("test_stale_ok", _stale_ok)
        async with AsyncSessionLocal() as session:
            session.add(
                AsyncJob(
                    job_id=f"job_stale_{suffix}",
                    job_type="test_stale_ok",
                    dedupe_key=stale_key,
                    payload={"user_id": user_id},
                    status="running",
                    attempts=0,
                    run_after=t0,
                    locked_at=t0 - timedelta(seconds=120),
                )
            )
            await session.commit()

        assert await worker.process_one(now=t0) is True
        assert reclaimed_flag is True
        async with AsyncSessionLocal() as session:
            stale_job = (
                await session.execute(select(AsyncJob).where(AsyncJob.dedupe_key == stale_key))
            ).scalar_one()
            assert stale_job.status == "done"

        # 3. 同一 app_token 的并发写入严格串行（FakeBitableClient 检测到并发即抛 AssertionError）
        await _seed_feishu_user_and_plan(user_id)
        async with AsyncSessionLocal() as session:
            dlog = await insert_diet_log(
                session,
                user_id=user_id,
                local_date=date(2026, 5, 4),
                meal_type="lunch",
                logging_precision="fine",
                calories=550.0,
                protein_g=45.0,
                carbs_g=60.0,
                fat_g=12.0,
                items=[],
                client_request_id=f"req_lock_{suffix}",
            )
            await upsert_biometric_log(
                session,
                user_id=user_id,
                local_date=date(2026, 5, 4),
                data=BiometricInput(weight_kg=74.5, sleep_hours=7.5),
                readiness_score=85,
            )
            await session.commit()

        fake_client = _FakeBitableClient(write_delay=0.02)
        projector = WorkbookProjector(fake_client)

        async def _run_sync() -> None:
            async with AsyncSessionLocal() as s:
                await projector.sync_plan(s, user_id, today_override=date(2026, 5, 4))
                await s.commit()

        async def _run_diet() -> None:
            async with AsyncSessionLocal() as s:
                await projector.upsert_diet(s, user_id, dlog.id)
                await s.commit()

        async def _run_body() -> None:
            async with AsyncSessionLocal() as s:
                await projector.upsert_body(s, user_id, "2026-05-04")
                await s.commit()

        # 并发触发三种同步，验证 app_token 锁与 init 锁防止任何重叠写入
        await asyncio.gather(_run_sync(), _run_diet(), _run_body())
        assert fake_client.create_app_calls == 1
    finally:
        await _cleanup_m2a_user(user_id, extra_dedupe_prefixes=[f"test_fail_job:{user_id}"])


# =============================================================================
# 3. 训练本懒初始化：只创建一次、故障中断可重入不重复创建、发送带 open_url 的就绪卡片
# =============================================================================


async def test_m2a_workbook_reentrant_initialization_and_ready_card() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_init_{suffix}"
    user_id = f"feishu_{open_id}"
    sent_cards: list[tuple[str, CoachCard]] = []

    async def _fake_notifier(target_open_id: str, card: CoachCard) -> str:
        sent_cards.append((target_open_id, card))
        return f"om_ready_{len(sent_cards)}"

    fake_client = _FakeBitableClient()
    fake_client.fail_on_table_call = 2  # 建第 2 张表时模拟失败
    projector = WorkbookProjector(fake_client, notifier=_fake_notifier)

    try:
        await _seed_feishu_user_and_plan(user_id)

        # 第 1 次初始化：建好 app + 第 1 张表，在第 2 张表失败
        with pytest.raises(RuntimeError, match="模拟建表步骤临时失败"):
            async with AsyncSessionLocal() as session:
                await projector.ensure_workbook(session, user_id)

        assert fake_client.create_app_calls == 1
        assert fake_client.create_table_calls == 2  # 第 1 张成功，第 2 张失败
        assert len(sent_cards) == 0

        # 第 2 次重试：注入协作者失败，验证已建 app 和第 1 张表绝不重复创建
        fake_client.fail_on_table_call = None
        fake_client.fail_on_collaborator = True
        with pytest.raises(RuntimeError, match="模拟添加协作者接口超时"):
            async with AsyncSessionLocal() as session:
                await projector.ensure_workbook(session, user_id)

        assert fake_client.create_app_calls == 1
        assert fake_client.create_table_calls == 4  # 只补建第 2、3 张表（共 2 次新调用）
        assert fake_client.create_view_calls == 2  # 训练日志 2 个视图建好
        assert len(sent_cards) == 0

        # 第 3 次重试：恢复协作者接口，补完协作者与就绪卡片
        fake_client.fail_on_collaborator = False
        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)

        assert fake_client.create_app_calls == 1
        assert fake_client.create_table_calls == 4
        assert fake_client.create_view_calls == 2
        assert fake_client.collaborator_calls == 2
        assert fake_client.collaborators == [(wb.app_token, open_id, "full_access")]
        assert len(sent_cards) == 1
        assert sent_cards[0][0] == open_id
        rendered = render_feishu_card(sent_cards[0][1])
        btn = next(el for el in rendered["body"]["elements"] if el.get("tag") == "button")
        assert btn["behaviors"] == [{"type": "open_url", "default_url": wb.url}]

        # 第 4 次再次调用：完全幂等，不重复建任何对象、不重复发卡
        async with AsyncSessionLocal() as session:
            await projector.ensure_workbook(session, user_id)
        assert fake_client.create_app_calls == 1
        assert len(sent_cards) == 1
    finally:
        await _cleanup_m2a_user(user_id)


# =============================================================================
# 4. 训练日志 14 天窗口、列归属隔离、变更删除/「计划已调整」与饮食/身体数据同步
# =============================================================================


async def test_m2a_workout_diet_and_body_sync_column_ownership_semantics() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_sync_{suffix}"
    today = date(2026, 5, 4)  # 周一（14 天内周一/三/五各出现 2 次 -> 6 个训练日 × 2 动作 = 12 行）
    fake_client = _FakeBitableClient()
    projector = WorkbookProjector(fake_client)

    try:
        plan_id = await _seed_feishu_user_and_plan(user_id, weekdays=(1, 3, 5), sets=3)

        # 1. 首次同步 -> 恰好 12 行，重复同步仍为 12 行
        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()
        async with AsyncSessionLocal() as session:
            wb = await session.get(FeishuWorkbook, user_id)
            assert wb is not None
        workout_tid = str(wb.table_ids["workout"])
        rows = await fake_client.list_records(wb.app_token, workout_tid)
        assert len(rows) == 12
        assert all(r.fields["完成状态"] == "待训练" for r in rows)

        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()
        assert len(await fake_client.list_records(wb.app_token, workout_tid)) == 12

        # 2. 模拟用户在两行上填写了个人列：
        #    - 周一（保留在后续计划中）填写了 实际重量=60、备注="状态很好"
        #    - 周五（后续计划将移除周五）填写了 实际重量=50、完成状态="已完成"
        async with AsyncSessionLocal() as session:
            maps = list(
                (
                    await session.execute(
                        select(ProjectionMap).where(
                            ProjectionMap.user_id == user_id,
                            ProjectionMap.target == TARGET_WORKOUT,
                        )
                    )
                )
                .scalars()
                .all()
            )
        map_by_entity = {m.entity_id: m.target_id for m in maps}
        mon_rec_id = map_by_entity["2026-05-04:1"]
        fri_filled_rec_id = map_by_entity["2026-05-08:1"]
        fri_empty_rec_id = map_by_entity["2026-05-08:2"]

        fake_client.records[(wb.app_token, workout_tid)][mon_rec_id].update(
            {
                "实际重量": 60,
                "每组实际次数": "10,10,9",
                "RPE": 8,
                "完成状态": "已完成",
                "备注": "很稳",
            }
        )
        fake_client.records[(wb.app_token, workout_tid)][fri_filled_rec_id].update(
            {"实际重量": 50, "完成状态": "已完成", "备注": "提前练过"}
        )

        # 3. 升级计划（版本 1 -> 2）：改为仅周一/周三训练，且组数改为 4 组
        updated_plan = _sample_workout_plan(weekdays=(1, 3), sets=4)
        async with AsyncSessionLocal() as session:
            await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=user_id,
                expected_version=1,
                workout_plan=updated_plan.model_dump(mode="json"),
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()

        store = fake_client.records[(wb.app_token, workout_tid)]
        # 周一保留行：后端列已更新为 v2 / 4×8-12，用户列完好无损
        assert store[mon_rec_id]["计划版本"] == 2
        assert store[mon_rec_id]["目标组数×次数"] == "4×8-12"
        assert store[mon_rec_id]["实际重量"] == 60
        assert store[mon_rec_id]["每组实际次数"] == "10,10,9"
        assert store[mon_rec_id]["完成状态"] == "已完成"
        assert store[mon_rec_id]["备注"] == "很稳"

        # 被移除的周五空行：已被删除
        assert fri_empty_rec_id not in store
        # 被移除但用户填过数据的周五行：保留且标记「计划已调整」，用户重量与备注仍在
        assert fri_filled_rec_id in store
        assert store[fri_filled_rec_id]["完成状态"] == "计划已调整"
        assert store[fri_filled_rec_id]["实际重量"] == 50
        assert store[fri_filled_rec_id]["备注"] == "提前练过"

        # 4. 饮食同步：入账后在「饮食记录」出现对应行
        async with AsyncSessionLocal() as session:
            dlog = await insert_diet_log(
                session,
                user_id=user_id,
                local_date=today,
                meal_type="dinner",
                logging_precision="fine",
                calories=640.0,
                protein_g=48.0,
                carbs_g=65.0,
                fat_g=16.0,
                items=[
                    MealFoodEstimate(
                        food_id="lean_beef",
                        name="瘦牛肉",
                        grams=150.0,
                        calories=225.0,
                        protein_g=33.0,
                        carbs_g=0.0,
                        fat_g=9.0,
                    )
                ],
                client_request_id=f"req_diet_{suffix}",
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            await projector.upsert_diet(session, user_id, dlog.id)
            await session.commit()
        diet_rows = await fake_client.list_records(wb.app_token, str(wb.table_ids["diet"]))
        assert len(diet_rows) == 1
        assert diet_rows[0].fields["餐次"] == "晚餐"
        assert diet_rows[0].fields["热量(kcal)"] == 640.0
        assert "瘦牛肉" in diet_rows[0].fields["食物明细"]

        # 5. 身体数据同步：用户列仅在建行时写入一次，后续同步不覆盖
        async with AsyncSessionLocal() as session:
            await upsert_biometric_log(
                session,
                user_id=user_id,
                local_date=today,
                data=BiometricInput(weight_kg=74.8, sleep_hours=7.5),
                readiness_score=80,
            )
            await session.commit()
        async with AsyncSessionLocal() as session:
            await projector.upsert_body(session, user_id, today.isoformat())
            await session.commit()

        body_tid = str(wb.table_ids["body"])
        body_rows = await fake_client.list_records(wb.app_token, body_tid)
        assert len(body_rows) == 1
        body_rec_id = body_rows[0].record_id
        assert body_rows[0].fields["体重(kg)"] == 74.8
        assert body_rows[0].fields["准备度分数"] == 80
        assert body_rows[0].fields["恢复区间"] == "绿灯"

        # 模拟用户在表格里手动把体重改为 73.2，随后后端上报新准备度 58 与 PG 体重 75.9
        fake_client.records[(wb.app_token, body_tid)][body_rec_id]["体重(kg)"] = 73.2
        async with AsyncSessionLocal() as session:
            await upsert_biometric_log(
                session,
                user_id=user_id,
                local_date=today,
                data=BiometricInput(weight_kg=75.9, sleep_hours=5.5),
                readiness_score=58,
            )
            await session.commit()
        async with AsyncSessionLocal() as session:
            await projector.upsert_body(session, user_id, today.isoformat())
            await session.commit()

        updated_body = fake_client.records[(wb.app_token, body_tid)][body_rec_id]
        assert updated_body["准备度分数"] == 58
        assert updated_body["恢复区间"] == "黄灯"
        assert updated_body["体重(kg)"] == 73.2  # 用户列严禁被覆盖
        assert updated_body["睡眠时长(h)"] == 7.5  # 保持建行值，不被后续覆盖
    finally:
        await _cleanup_m2a_user(user_id)


# =============================================================================
# 5. 滚动清理：删除过期飞书行且保留 PG 历史 + 超 500 条自动分批 + 超 1900 行预警裁剪
# =============================================================================


async def test_m2a_prune_retention_preserves_pg_chunks_over_500_and_warns_over_1900(
    caplog: pytest.LogCaptureFixture,
) -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_prn_{suffix}"
    today = date(2026, 5, 4)
    fake_client = _FakeBitableClient()
    projector = WorkbookProjector(fake_client)

    try:
        await _seed_feishu_user_and_plan(user_id)
        async with AsyncSessionLocal() as session:
            wb = await projector.ensure_workbook(session, user_id)

        diet_tid = str(wb.table_ids["diet"])
        workout_tid = str(wb.table_ids["workout"])

        # 1. 在 PG 中插入一条 200 天前的饮食记录（超过 6 个月保留期）并同步到飞书
        old_date = today - timedelta(days=200)
        async with AsyncSessionLocal() as session:
            old_diet = await insert_diet_log(
                session,
                user_id=user_id,
                local_date=old_date,
                meal_type="breakfast",
                logging_precision="fine",
                calories=420.0,
                protein_g=25.0,
                carbs_g=50.0,
                fat_g=10.0,
                items=[],
                client_request_id=f"req_old_{suffix}",
            )
            await session.commit()
        async with AsyncSessionLocal() as session:
            await projector.upsert_diet(session, user_id, old_diet.id)
            await session.commit()

        # 2. 在饮食表中额外塞入 620 条过期记录（检验 > 500 条自动分批删除）+ 1 条近期记录
        diet_store = fake_client.records[(wb.app_token, diet_tid)]
        for i in range(620):
            diet_store[f"rec_exp_{i}"] = {"日期": date_to_bitable_ms(today - timedelta(days=220))}
        diet_store["rec_fresh_diet"] = {"日期": date_to_bitable_ms(today - timedelta(days=5))}

        # 3. 训练日志表塞入 1,920 条未过期记录（验证超 1900 行记 warning 并裁剪 20 条最旧行）
        workout_store = fake_client.records[(wb.app_token, workout_tid)]
        for i in range(WORKBOOK_ROW_WARN_THRESHOLD + 20):
            d = today - timedelta(days=(i % 200) + 1)
            workout_store[f"rec_w_{i:04d}"] = {"日期": date_to_bitable_ms(d)}

        with caplog.at_level(logging.WARNING):
            async with AsyncSessionLocal() as session:
                deleted = await projector.prune(session, user_id, today_override=today)
                await session.commit()

        assert deleted["diet"] == 621  # 620 + old_diet
        assert deleted["workout"] == 20  # 1920 -> 1900
        assert len(fake_client.records[(wb.app_token, diet_tid)]) == 1
        assert "rec_fresh_diet" in fake_client.records[(wb.app_token, diet_tid)]
        assert len(fake_client.records[(wb.app_token, workout_tid)]) == WORKBOOK_ROW_WARN_THRESHOLD

        # 验证自动分批（每次 <= 500，且 diet 621 条被拆成 500 + 121）
        assert all(size <= MAX_BITABLE_BATCH_SIZE for size in fake_client.delete_batch_sizes)
        assert 500 in fake_client.delete_batch_sizes
        assert 121 in fake_client.delete_batch_sizes
        assert any("预警阈值" in rec.message for rec in caplog.records)

        # 验证 PG 中的业务饮食记录不受清理影响，仅 projection_map 被移除
        async with AsyncSessionLocal() as session:
            pg_diet = await session.get(DietLog, old_diet.id)
            assert pg_diet is not None
            pmap = (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.target == TARGET_DIET,
                        ProjectionMap.entity_id == old_diet.id,
                    )
                )
            ).scalar_one_or_none()
            assert pmap is None
    finally:
        await _cleanup_m2a_user(user_id)


# =============================================================================
# 6. 菜单「打开训练本」：未创建提示 vs 已创建带 open_url 按钮卡片 + Worker 每日调度
# =============================================================================


async def test_m2a_menu_open_workbook_both_states_and_daily_scheduler() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_menu_wb_{suffix}"
    user_id = f"feishu_{open_id}"

    class _MenuAdapter(FeishuChannelAdapter):
        def __init__(self) -> None:
            self.app_id = "cli_menu"
            self._app_secret = "sec_menu"
            self.owner_open_id = open_id
            self.sent_cards: list[tuple[str, CoachCard]] = []

        async def send_card(self, target_id: str, card: CoachCard) -> str | None:
            self.sent_cards.append((target_id, card))
            return f"om_wb_{len(self.sent_cards)}"

    adapter = _MenuAdapter()

    try:
        # 1. 训练本尚未创建 -> 提示「完成建档并确认方案后会自动创建」
        card_before = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_open_workbook",
        )
        assert card_before is not None
        assert "完成建档并确认方案后会自动创建" in card_before.markdown_body
        assert card_before.actions == []

        # 2. 登记训练本后 -> 返回带 open_url 链接按钮的卡片
        await _seed_feishu_user_and_plan(user_id)
        wb_url = f"https://feishu.cn/base/bascn_{suffix}"
        async with AsyncSessionLocal() as session:
            await upsert_feishu_workbook(
                session,
                user_id=user_id,
                app_token=f"bascn_{suffix}",
                url=wb_url,
                table_ids={"workout": "tbl_w", "body": "tbl_b", "diet": "tbl_d"},
            )
            await session.commit()

        card_after = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_open_workbook",
        )
        assert card_after is not None
        assert len(card_after.actions) == 1
        assert card_after.actions[0].url == wb_url
        rendered = render_feishu_card(card_after)
        btn = next(el for el in rendered["body"]["elements"] if el.get("tag") == "button")
        assert btn["behaviors"] == [{"type": "open_url", "default_url": wb_url}]

        # 3. 进程内日级调度器按用户本地时区每天入队一次滚动同步与清理任务
        fake_client = _FakeBitableClient()
        projector = WorkbookProjector(fake_client)
        worker = OutboxWorker(enable_daily_scheduler=True)
        register_workbook_handlers(worker, projector)

        now_utc = datetime(2026, 5, 4, 2, 0, 0, tzinfo=UTC)
        added_first = await worker.enqueue_daily_workbook_jobs(now_utc=now_utc)
        assert added_first >= 2
        added_second = await worker.enqueue_daily_workbook_jobs(now_utc=now_utc)
        assert added_second == 0

        # 验证 upsert_projection_map 覆盖幂等
        async with AsyncSessionLocal() as session:
            await upsert_projection_map(
                session,
                user_id=user_id,
                entity_type="workout_row",
                entity_id="2026-05-04:1",
                target=TARGET_WORKOUT,
                target_id="rec_1",
            )
            await upsert_projection_map(
                session,
                user_id=user_id,
                entity_type="workout_row",
                entity_id="2026-05-04:1",
                target=TARGET_WORKOUT,
                target_id="rec_2",
            )
            await session.commit()
        async with AsyncSessionLocal() as session:
            row = (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.entity_id == "2026-05-04:1",
                    )
                )
            ).scalar_one()
            assert row.target_id == "rec_2"
    finally:
        await _cleanup_m2a_user(user_id)


# =============================================================================
# 7. 第 1 轮返工回归：分批立即提交 + client_token 幂等、按需睡眠/提交唤醒、负时区与字段语义
# =============================================================================


async def test_m2a_retry_idempotency_after_partial_batch_or_update_failure() -> None:
    suffix = uuid4().hex[:8]
    uid_batch = f"feishu_ou_b2_{suffix}"
    uid_upd = f"feishu_ou_u2_{suffix}"
    today = date(2026, 5, 4)  # 周一，14 天内周一/三/五共 6 天 × 2 动作 = 12 行

    try:
        # 场景 A：第 2 批创建失败 -> 重试后第 1 批不重复创建，最终仍恰好 12 行
        await _seed_feishu_user_and_plan(uid_batch, weekdays=(1, 3, 5), sets=3)
        fake_a = _FakeBitableClient()
        fake_a.fail_on_create_batch = 2
        projector_a = WorkbookProjector(fake_a, batch_size=4)

        with pytest.raises(RuntimeError, match="模拟第 N 批批量创建失败"):
            async with AsyncSessionLocal() as session:
                await projector_a.sync_plan(session, uid_batch, today_override=today)

        async with AsyncSessionLocal() as session:
            wb_a = await session.get(FeishuWorkbook, uid_batch)
            assert wb_a is not None
        wtid_a = str(wb_a.table_ids["workout"])
        # 第 1 批 4 行已建且已立即落库 projection_map
        assert len(fake_a.records[(wb_a.app_token, wtid_a)]) == 4

        fake_a.fail_on_create_batch = None
        async with AsyncSessionLocal() as session:
            await projector_a.sync_plan(session, uid_batch, today_override=today)
            await session.commit()
        assert len(fake_a.records[(wb_a.app_token, wtid_a)]) == 12
        # 验证 client_token 重复调用幂等（模拟网络丢包重试）
        tok = make_batch_client_token(uid_batch, "workout", ["2026-05-04:1"])
        ids_1 = await fake_a.batch_create_records(
            wb_a.app_token, wtid_a, [{"动作": "测试"}], client_token=tok
        )
        ids_2 = await fake_a.batch_create_records(
            wb_a.app_token, wtid_a, [{"动作": "测试"}], client_token=tok
        )
        assert ids_1 == ids_2
        assert len(fake_a.records[(wb_a.app_token, wtid_a)]) == 13

        # 场景 B：新行创建成功后后续更新步骤抛错 -> Worker 重试 -> 飞书侧无重复行
        plan_id = await _seed_feishu_user_and_plan(uid_upd, weekdays=(1, 3), sets=3)
        fake_b = _FakeBitableClient()
        projector_b = WorkbookProjector(fake_b)
        async with AsyncSessionLocal() as session:
            await projector_b.sync_plan(session, uid_upd, today_override=today)
            await session.commit()
        async with AsyncSessionLocal() as session:
            wb_b = await session.get(FeishuWorkbook, uid_upd)
            assert wb_b is not None
        wtid_b = str(wb_b.table_ids["workout"])
        assert len(fake_b.records[(wb_b.app_token, wtid_b)]) == 8  # 周一/三共 4 天 × 2 动作

        # 升级计划增加周五（新增 4 行 + 更新已有 8 行），并注入更新步骤失败
        expanded_plan = _sample_workout_plan(weekdays=(1, 3, 5), sets=4)
        async with AsyncSessionLocal() as session:
            await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=uid_upd,
                expected_version=1,
                workout_plan=expanded_plan.model_dump(mode="json"),
            )
            await enqueue_projection(
                session,
                job_type="workbook_sync_plan",
                entity_ref={"user_id": uid_upd, "entity_type": "active_plan", "entity_id": plan_id},
                dedupe_key=f"workbook_sync_plan:{uid_upd}",
            )
            await session.commit()

        async def _sync_with_fixed_today(s: Any, payload: dict[str, Any]) -> None:
            await projector_b.sync_plan(s, str(payload["user_id"]), today_override=today)

        worker_b = OutboxWorker(
            handlers={"workbook_sync_plan": _sync_with_fixed_today},
            base_backoff_seconds=5,
            enable_daily_scheduler=False,
        )
        fake_b.fail_on_update = True
        t0 = datetime.now(UTC) + timedelta(seconds=1)
        assert await worker_b.process_one(now=t0) is True
        # 新增的 4 行已建且已立即提交映射，总数 12 行
        assert len(fake_b.records[(wb_b.app_token, wtid_b)]) == 12

        # 恢复更新后 Worker 重试：总数保持 12 行，绝无重复
        fake_b.fail_on_update = False
        assert await worker_b.process_one(now=t0 + timedelta(seconds=10)) is True
        assert len(fake_b.records[(wb_b.app_token, wtid_b)]) == 12
    finally:
        await _cleanup_m2a_user(uid_batch)
        await _cleanup_m2a_user(uid_upd)


async def test_m2a_worker_idle_sleep_commit_wakeup_and_rollback_no_wakeup() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_idle_{suffix}"
    handled_ids: list[str] = []
    handled_event = asyncio.Event()
    claim_calls = 0
    daily_calls = 0

    class _CountingWorker(OutboxWorker):
        async def claim_next_job(self, session: Any, *, now: datetime | None = None) -> Any:
            nonlocal claim_calls
            claim_calls += 1
            return await super().claim_next_job(session, now=now)

        async def enqueue_daily_workbook_jobs(self, *, now_utc: datetime | None = None) -> int:
            nonlocal daily_calls
            daily_calls += 1
            return 0

    async def _ok_handler(session: Any, payload: dict[str, Any]) -> None:
        handled_ids.append(str(payload.get("entity_id", "")))
        handled_event.set()

    worker = _CountingWorker(
        handlers={"test_wake_job": _ok_handler},
        max_idle_seconds=3600,
        enable_daily_scheduler=True,
    )

    try:
        worker.start()
        # 等待首次启动排空进入按需睡眠
        await asyncio.sleep(0.15)
        claims_after_boot = claim_calls
        daily_after_boot = daily_calls
        assert claims_after_boot >= 1
        assert daily_after_boot == 1

        # 1. 空闲窗口内不触发任何轮询领取或日级调度查询（让 Neon 可正常休眠）
        await asyncio.sleep(0.25)
        assert claim_calls == claims_after_boot
        assert daily_calls == daily_after_boot

        # 2. 入队但回滚：不得唤醒 Worker
        async with AsyncSessionLocal() as session:
            await enqueue_projection(
                session,
                job_type="test_wake_job",
                entity_ref={"user_id": user_id, "entity_id": "rolled_back"},
                dedupe_key=f"test_wake_rb:{user_id}",
            )
            await session.rollback()

        await asyncio.sleep(0.15)
        assert claim_calls == claims_after_boot
        assert handled_ids == []

        # 3. 入队并提交：after_commit 立即唤醒 Worker 处理，且日级调度仍受 10 分钟节流不重跑
        async with AsyncSessionLocal() as session:
            await enqueue_projection(
                session,
                job_type="test_wake_job",
                entity_ref={"user_id": user_id, "entity_id": "committed_1"},
                dedupe_key=f"test_wake_ok:{user_id}",
            )
            await session.commit()

        await asyncio.wait_for(handled_event.wait(), timeout=2.0)
        assert handled_ids == ["committed_1"]
        assert daily_calls == 1
    finally:
        await worker.stop()
        await _cleanup_m2a_user(
            user_id,
            extra_dedupe_prefixes=[f"test_wake_ok:{user_id}", f"test_wake_rb:{user_id}"],
        )


async def test_m2a_negative_utc_timezone_workout_fields_and_ready_card_retry() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_la_{suffix}"
    user_id = f"feishu_{open_id}"
    la_tz = "America/Los_Angeles"
    target_date = date(2026, 5, 4)

    # 1. 负时区（America/Los_Angeles）日期往返不得错位到前一天
    ms = date_to_bitable_ms(target_date, la_tz)
    assert datetime.fromtimestamp(ms / 1000.0, tz=ZoneInfo(la_tz)).date() == target_date
    assert parse_bitable_date(ms, la_tz) == target_date

    notify_attempts = 0
    return_none = True

    async def _flaky_notifier(target_open_id: str, card: CoachCard) -> str | None:
        nonlocal notify_attempts
        notify_attempts += 1
        if return_none:
            return None
        return f"om_ready_ok_{notify_attempts}"

    fake_client = _FakeBitableClient()
    projector = WorkbookProjector(fake_client, notifier=_flaky_notifier)

    try:
        # 构造 America/Los_Angeles 时区用户并激活计划
        profile = _sample_profile().model_copy(update={"timezone": la_tz})
        policy, _ = build_goal_policy(profile)
        workout_plan = _sample_workout_plan(weekdays=(1,), sets=3)
        diet_plan = DietPlan(
            target_calories=2000.0,
            actual_calories=2000.0,
            protein_g=140.0,
            carbs_g=200.0,
            fat_g=60.0,
            meals=[],
        )
        async with AsyncSessionLocal() as session:
            await ensure_user(session, user_id)
            await upsert_user_profile(session, user_id, profile)
            session.add(
                ActivePlan(
                    id=f"pln_la_{suffix}",
                    user_id=user_id,
                    thread_id=f"thr_la_{suffix}",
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

        # 2. 就绪卡片发送返回 None 时不得标记 _ready_card_sent；下次自动补发
        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=target_date)
            await session.commit()
        async with AsyncSessionLocal() as session:
            wb = await session.get(FeishuWorkbook, user_id)
            assert wb is not None
            assert not wb.table_ids.get("_ready_card_sent")
        assert notify_attempts == 1

        # 检查 LA 时区日期与字段语义（「组间休息（秒）」填休息秒数，「目标重量或RPE」留空）
        wtid = str(wb.table_ids["workout"])
        rows = await fake_client.list_records(wb.app_token, wtid)
        assert len(rows) == 4  # 14 天内 2 个周一 × 2 动作
        dates_parsed = sorted({parse_bitable_date(r.fields["日期"], la_tz) for r in rows})
        assert dates_parsed == [date(2026, 5, 4), date(2026, 5, 11)]
        for row in rows:
            assert row.fields["目标重量或RPE"] == ""
            assert row.fields["组间休息（秒）"] in (60, 90)

        # 恢复 notifier 返回 message_id -> 成功补发并标记，第 3 次不再重复发
        return_none = False
        async with AsyncSessionLocal() as session:
            wb2 = await projector.ensure_workbook(session, user_id)
            assert wb2.table_ids.get("_ready_card_sent") is True
        assert notify_attempts == 2

        async with AsyncSessionLocal() as session:
            await projector.ensure_workbook(session, user_id)
        assert notify_attempts == 2
    finally:
        await _cleanup_m2a_user(user_id)


# =============================================================================
# 真机回归：client_token 必须为 UUIDv4；飞书自动创建的默认数据表需清理
# =============================================================================


def test_batch_client_token_is_deterministic_uuid4() -> None:
    from app.projections.workbook import make_batch_client_token

    token_a = make_batch_client_token("feishu_ou_x", "workout", ["2026-12-17:1", "2026-12-17:2"])
    token_b = make_batch_client_token("feishu_ou_x", "workout", ["2026-12-17:1", "2026-12-17:2"])
    token_c = make_batch_client_token("feishu_ou_x", "workout", ["2026-12-18:1"])
    assert token_a == token_b
    assert token_a != token_c
    assert UUID(token_a).version == 4


async def test_real_client_split_batches_use_distinct_uuid4_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.projections.bitable_client import FeishuBitableClient

    client = FeishuBitableClient(app_id="cli_test", app_secret="sec_test")
    seen_tokens: list[str | None] = []

    def _fake_batch_create(app_token, table_id, batch, token):  # noqa: ANN001
        seen_tokens.append(token)
        return [f"rec_{len(seen_tokens)}_{i}" for i in range(len(batch))]

    monkeypatch.setattr(client, "_batch_create_sync", _fake_batch_create)
    base_token = "ea9f81f0-fe87-4fc0-817a-9f7196806768"
    ids = await client.batch_create_records(
        "bascn_x", "tbl_x", [{"动作": f"a{i}"} for i in range(1200)], client_token=base_token
    )
    assert len(ids) == 1200
    assert len(seen_tokens) == 3
    assert len(set(seen_tokens)) == 3
    assert all(t is not None and UUID(t).version == 4 for t in seen_tokens)


async def test_default_blank_table_is_removed_but_kept_when_user_filled_it() -> None:
    suffix = uuid4().hex[:8]
    users = [f"feishu_ou_deftbl_{suffix}_a", f"feishu_ou_deftbl_{suffix}_b"]

    async def _notifier(_open_id: str, _card: CoachCard) -> str:
        return "om_ready"

    try:
        # A. 默认表只有空白记录 -> 初始化完成后被删除
        client_a = _FakeBitableClient()
        await _seed_feishu_user_and_plan(users[0])
        async with AsyncSessionLocal() as session:
            wb_a = await WorkbookProjector(client_a, notifier=_notifier).ensure_workbook(
                session, users[0]
            )
        default_a = wb_a.table_ids["_default_table_id"]
        assert (wb_a.app_token, default_a) in client_a.deleted_tables
        assert (wb_a.app_token, default_a) not in client_a.tables
        assert wb_a.table_ids["_default_table_cleaned"] is True
        assert len([k for k in client_a.tables if k[0] == wb_a.app_token]) == 3

        # B. 用户已在默认表填写内容 -> 保留不删
        client_b = _FakeBitableClient()
        original_create_app = client_b.create_app

        async def _create_app_with_content(name: str, *, time_zone: str = "Asia/Shanghai"):
            info = await original_create_app(name, time_zone=time_zone)
            rows = client_b.records[(info.app_token, info.default_table_id)]
            first_rid = next(iter(rows))
            rows[first_rid] = {"文本": "我自己记的笔记"}
            return info

        client_b.create_app = _create_app_with_content  # type: ignore[method-assign]
        await _seed_feishu_user_and_plan(users[1])
        async with AsyncSessionLocal() as session:
            wb_b = await WorkbookProjector(client_b, notifier=_notifier).ensure_workbook(
                session, users[1]
            )
        assert client_b.deleted_tables == []
        assert wb_b.table_ids["_default_table_cleaned"] is True
    finally:
        for uid in users:
            await _cleanup_m2a_user(uid)
