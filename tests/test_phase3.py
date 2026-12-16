import asyncio
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, select

from app.agent.orchestrator import CoachReply, parse_telemetry_command
from app.channels.base import CoachCard
from app.channels.feishu import (
    FeishuChannelAdapter,
    _bind_ws_event_loop,
    _build_feishu_event_handler,
    build_coach_reply_card,
    build_proactive_card,
    extract_text_from_feishu_content,
    is_allowed_feishu_sender,
    render_feishu_card,
)
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    DailySessionOverride,
    DietLog,
    EventIdempotencyLog,
    User,
)
from app.core.proactive import is_quiet_hours
from app.core.repository import (
    ensure_user,
    insert_diet_log,
    upsert_biometric_log,
    upsert_user_profile,
)
from app.schemas.diet import MealFoodEstimate
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.schemas.telemetry import BiometricInput
from app.tools.metabolism import build_goal_policy


async def _cleanup_phase3_test_user(user_id: str) -> None:
    """清理 Phase 3 测试产生的幂等表与用户主表（级联清理体征、打卡、饮食、记忆与计划）。"""
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.like(f"proactive:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"diet_confirm:{user_id}:%")
            )
        )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


def _sample_profile() -> UserProfile:
    return UserProfile(
        gender="male",
        age=28,
        height_cm=175.0,
        weight_kg=75.0,
        goal="fat_loss",
        days_per_week=3,
        cooking_condition="self_cook",
        timezone="Asia/Shanghai",
        baseline_sleep_hours=7.5,
        parq_confirmed=True,
        medical_red_flags=[],
    )


def _sample_workout_plan(day_index: int = 1) -> WorkoutPlan:
    return WorkoutPlan(
        summary="三分化减脂抗阻训练计划",
        weekly_schedule=[
            DailyWorkout(
                day_index=day_index,
                focus="上肢推举",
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
                        exercise_id="dumbbell_shoulder_press",
                        name="哑铃推举",
                        target_muscles=["shoulders", "triceps"],
                        sets=4,
                        reps_min=10,
                        reps_max=12,
                        rest_seconds=60,
                    ),
                ],
            ),
            DailyWorkout(
                day_index=3 if day_index != 3 else 4,
                focus="下肢训练",
                exercises=[
                    ExerciseItem(
                        exercise_id="goblet_squat",
                        name="高脚杯深蹲",
                        target_muscles=["quads", "glutes"],
                        sets=4,
                        reps_min=8,
                        reps_max=12,
                        rest_seconds=90,
                    )
                ],
            ),
        ],
    )


async def _seed_user_with_plan(
    user_id: str,
    *,
    is_sandbox: bool = True,
    day_index: int = 1,
    tdee_target: float = 2100.0,
    bmr: float = 1680.0,
) -> str:
    profile = _sample_profile()
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(day_index=day_index)
    diet_plan = DietPlan(
        target_calories=tdee_target,
        actual_calories=tdee_target,
        protein_g=140.0,
        carbs_g=210.0,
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
                bmr=Decimal(str(bmr)),
                tdee_target=Decimal(str(tdee_target)),
            )
        )
        await session.commit()
    return plan_id


# =============================================================================
# 1. 纯逻辑单元测试（体征清洗、指令解析、飞书 Card 2.0 渲染、静默窗口）
# =============================================================================


def test_biometric_input_lenient_sanitization_and_doms_validation() -> None:
    sanitized = BiometricInput.model_validate(
        {
            "sleep_hours": "",
            "hrv": "null",
            "rhr": 0,
            "weight_kg": -5,
        }
    )
    assert sanitized.sleep_hours is None
    assert sanitized.hrv is None
    assert sanitized.rhr is None
    assert sanitized.weight_kg is None

    valid = BiometricInput.model_validate(
        {
            "sleep_hours": "7.2",
            "hrv": 58.5,
            "rhr": 56,
            "weight_kg": 74.8,
            "doms": {"chest": 3, "quads": 4},
        }
    )
    assert valid.sleep_hours == 7.2
    assert valid.hrv == 58.5
    assert valid.rhr == 56
    assert valid.weight_kg == 74.8
    assert valid.doms == {"chest": 3, "quads": 4}

    with pytest.raises(ValidationError):
        BiometricInput.model_validate({"doms": {"chest": 6}})


def test_parse_telemetry_command_json_and_kv_aliases() -> None:
    kv = parse_telemetry_command("#telemetry sleep=6.5 hrv=42 rhr=64 weight=75.2")
    assert kv is not None
    assert kv.sleep_hours == 6.5
    assert kv.hrv == 42.0
    assert kv.rhr == 64
    assert kv.weight_kg == 75.2

    js = parse_telemetry_command(
        '#telemetry {"sleep": 7.5, "hrv": 60, "rhr": 55, "weight": 74.1, "source": "mock_panel"}'
    )
    assert js is not None
    assert js.sleep_hours == 7.5
    assert js.hrv == 60.0
    assert js.rhr == 55
    assert js.weight_kg == 74.1
    assert js.source == "mock_panel"

    assert parse_telemetry_command("hello world") is None
    assert parse_telemetry_command("#telemetry ") is None


def test_feishu_card_2_0_rendering_and_content_extraction() -> None:
    assert (
        extract_text_from_feishu_content('{"text": "@_user_1  今天还能吃多少  "}')
        == "今天还能吃多少"
    )

    yellow_reply = CoachReply(
        intent="telemetry",
        text="黄灯降载：今日组数缩减 25%。",
        card_type="readiness",
        card_payload={
            "local_date": "2026-05-04",
            "readiness": {"score": 64, "zone": "yellow", "level": "A"},
        },
    )
    card = build_coach_reply_card(yellow_reply)
    rendered = render_feishu_card(card)

    assert rendered["schema"] == "2.0"
    assert rendered["config"] == {"update_multi": True}
    assert "wide_screen_mode" not in rendered["config"]
    assert rendered["header"]["template"] == "orange"
    elements = rendered["body"]["elements"]
    assert elements[0]["tag"] == "markdown"
    assert "64 分" in elements[0]["content"]
    buttons = [el for el in elements if el["tag"] == "button"]
    assert [b["text"]["content"] for b in buttons] == ["照常练", "接受降载", "改主动恢复"]
    assert buttons[1]["type"] == "primary"
    assert buttons[1]["behaviors"][0]["type"] == "callback"
    assert buttons[1]["behaviors"][0]["value"]["action_id"] == "readiness_accept_deload"

    diet_reply = CoachReply(
        intent="diet_photo",
        text="已识别本餐约 620 kcal。",
        card_type="diet_preview",
        card_payload={"meal_type": "lunch", "logging_precision": "fine", "total_calories": 620.0},
    )
    diet_rendered = render_feishu_card(build_coach_reply_card(diet_reply))
    assert diet_rendered["schema"] == "2.0"
    assert diet_rendered["config"] == {"update_multi": True}
    diet_buttons = [el for el in diet_rendered["body"]["elements"] if el["tag"] == "button"]
    assert [b["text"]["content"] for b in diet_buttons] == ["确认入账", "放弃"]
    assert diet_buttons[0]["behaviors"][0]["value"] == {"action_id": "diet_confirm_meal"}
    assert diet_buttons[1]["behaviors"][0]["value"] == {"action_id": "diet_discard_meal"}

    safety_rendered = render_feishu_card(
        build_coach_reply_card(CoachReply(intent="safety_blocked", text="请立即就医"))
    )
    assert safety_rendered["header"]["template"] == "red"

    memory_rendered = render_feishu_card(
        build_coach_reply_card(CoachReply(intent="memory_saved", text="已记住不爱吃香菜"))
    )
    assert memory_rendered["header"]["template"] == "green"

    red_reply = CoachReply(
        intent="telemetry",
        text="红灯主动恢复：建议置换为 20 分钟轻有氧与动态拉伸。",
        card_type="readiness",
        card_payload={
            "local_date": "2026-05-04",
            "readiness": {"score": 38, "zone": "red", "level": "A"},
        },
    )
    red_rendered = render_feishu_card(build_coach_reply_card(red_reply))
    assert red_rendered["header"]["template"] == "red"
    red_buttons = [el for el in red_rendered["body"]["elements"] if el["tag"] == "button"]
    assert [b["text"]["content"] for b in red_buttons] == ["改主动恢复", "接受降载"]
    assert red_buttons[0]["type"] == "primary"

    proactive_rendered = render_feishu_card(
        build_proactive_card(
            "morning_checkin",
            "早安！今日训练安排：上肢推举。",
            payload={"local_date": "2026-05-04", "today_focus": "上肢推举"},
        )
    )
    assert proactive_rendered["schema"] == "2.0"
    assert proactive_rendered["header"]["template"] == "blue"
    assert any(el.get("tag") == "form" for el in proactive_rendered["body"]["elements"])

    assert is_allowed_feishu_sender("ou_anyone", "") is True
    assert is_allowed_feishu_sender("ou_owner_1", "ou_owner_1") is True
    assert is_allowed_feishu_sender("ou_stranger", "ou_owner_1") is False


def test_is_quiet_hours_asia_shanghai() -> None:
    # Asia/Shanghai = UTC+8
    assert is_quiet_hours("Asia/Shanghai", datetime(2026, 5, 4, 15, 0, tzinfo=UTC)) is True  # 23:00
    assert is_quiet_hours("Asia/Shanghai", datetime(2026, 5, 3, 23, 0, tzinfo=UTC)) is True  # 07:00
    assert is_quiet_hours("Asia/Shanghai", datetime(2026, 5, 4, 0, 0, tzinfo=UTC)) is False  # 08:00
    assert (
        is_quiet_hours("Asia/Shanghai", datetime(2026, 5, 4, 14, 0, tzinfo=UTC)) is False
    )  # 22:00


# =============================================================================
# 2. PostgreSQL 真实 API 集成测试（Webhook 轮换、日级调课、周级复盘、心跳与聊天）
# =============================================================================


async def test_webhook_token_rotation_and_biometrics_push(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"p3_wh_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}

    try:
        r1 = await api_client.post("/api/v1/telemetry/webhook-token/rotate", headers=headers)
        assert r1.status_code == 200
        token_1 = r1.json()["webhook_token"]
        assert token_1.startswith("wh_")

        push_ok = await api_client.post(
            "/api/v1/telemetry/webhook/biometrics",
            json={"sleep_hours": 7.5, "hrv": 58, "rhr": 56, "local_date": "2026-05-04"},
            headers={"X-Webhook-Token": token_1},
        )
        assert push_ok.status_code == 200
        assert push_ok.json()["readiness"]["score"] >= 0

        r2 = await api_client.post("/api/v1/telemetry/webhook-token/rotate", headers=headers)
        assert r2.status_code == 200
        token_2 = r2.json()["webhook_token"]
        assert token_2 != token_1

        push_old = await api_client.post(
            "/api/v1/telemetry/webhook/biometrics",
            json={"sleep_hours": 7.0, "local_date": "2026-05-04"},
            headers={"X-Webhook-Token": token_1},
        )
        assert push_old.status_code == 401
        assert push_old.json()["code"] == 1002

        push_new = await api_client.post(
            "/api/v1/telemetry/webhook/biometrics",
            json={"sleep_hours": 7.0, "local_date": "2026-05-04"},
            headers={"X-Webhook-Token": token_2},
        )
        assert push_new.status_code == 200
    finally:
        await _cleanup_phase3_test_user(user_id)


async def test_daily_autoregulation_full_lifecycle_and_workout_checkin(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"p3_daily_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}
    target_date = date(2026, 5, 4)  # Monday -> day_index == 1

    try:
        plan_id = await _seed_user_with_plan(user_id, is_sandbox=True, day_index=1)

        # 1. 医疗红线主诉 -> 0-Token 安全熔断
        red_flag_resp = await api_client.post(
            "/api/v1/telemetry/daily-adapt",
            json={
                "source": "manual_checkin",
                "local_date": target_date.isoformat(),
                "complaint_text": "今天跑步胸口痛头晕",
            },
            headers=headers,
        )
        assert red_flag_resp.status_code == 200
        red_flag_data = red_flag_resp.json()
        assert red_flag_data["safety_blocked"] is True
        assert red_flag_data["plan_adjusted"] is False

        # 2. <7 天穿戴冷启动 -> 自动降级 Level B 并标记 baseline_calibrating=True
        async with AsyncSessionLocal() as session:
            for offset in range(1, 4):
                await upsert_biometric_log(
                    session,
                    user_id=user_id,
                    local_date=target_date - timedelta(days=offset),
                    data=BiometricInput(source="apple_watch", hrv=60.0, rhr=58, sleep_hours=7.5),
                    readiness_score=85,
                )
            await session.commit()

        cold_resp = await api_client.post(
            "/api/v1/telemetry/daily-adapt",
            json={
                "source": "apple_watch",
                "local_date": target_date.isoformat(),
                "hrv": 58.0,
                "rhr": 58,
                "sleep_hours": 7.5,
            },
            headers=headers,
        )
        assert cold_resp.status_code == 200
        cold_data = cold_resp.json()
        assert cold_data["readiness"]["level"] == "B"
        assert cold_data["readiness"]["baseline_calibrating"] is True

        # 3. 补齐 >=7 天穿戴历史（共 8 天），触发 Level A 黄灯降载并乐观锁推进 plan_version
        async with AsyncSessionLocal() as session:
            for offset in range(4, 9):
                await upsert_biometric_log(
                    session,
                    user_id=user_id,
                    local_date=target_date - timedelta(days=offset),
                    data=BiometricInput(source="apple_watch", hrv=60.0, rhr=58, sleep_hours=7.5),
                    readiness_score=85,
                )
            await session.commit()

        yellow_resp = await api_client.post(
            "/api/v1/telemetry/daily-adapt",
            json={
                "source": "apple_watch",
                "local_date": target_date.isoformat(),
                "hrv": 48.0,
                "rhr": 64,
                "sleep_hours": 6.0,
            },
            headers=headers,
        )
        assert yellow_resp.status_code == 200
        yellow_data = yellow_resp.json()
        assert yellow_data["readiness"]["level"] == "A"
        assert yellow_data["readiness"]["zone"] == "yellow"
        assert yellow_data["plan_adjusted"] is True
        assert yellow_data["plan_version"] == 1

        async with AsyncSessionLocal() as session:
            plan_row = (
                await session.execute(select(ActivePlan).where(ActivePlan.id == plan_id))
            ).scalar_one()
            # M3a 修复模板污染：日级调课仅写 daily_session_overrides，不改周模板与 plan_version
            assert plan_row.plan_version == 1
            assert plan_row.workout_plan["weekly_schedule"][0]["exercises"][0]["sets"] == 4
            override_row = (
                await session.execute(
                    select(DailySessionOverride).where(
                        DailySessionOverride.user_id == user_id,
                        DailySessionOverride.local_date == target_date,
                    )
                )
            ).scalar_one()
            assert override_row.mode == "deload"
            assert override_row.adjusted_day["exercises"][0]["sets"] == 3

        # 4. 完成训练打卡 + 幂等重放校验
        checkin_payload = {
            "day_index": 1,
            "local_date": target_date.isoformat(),
            "status": "completed",
            "rpe_score": 7,
            "sets_detail": [
                {
                    "exercise_id": "barbell_bench_press",
                    "sets_completed": 3,
                    "reps_completed": 8,
                    "weight_kg": 60.0,
                    "hit_target": True,
                }
            ],
        }
        chk_1 = await api_client.post(
            "/api/v1/telemetry/workout-checkin",
            json=checkin_payload,
            headers=headers,
        )
        assert chk_1.status_code == 200
        assert chk_1.json()["idempotent_replay"] is False

        chk_2 = await api_client.post(
            "/api/v1/telemetry/workout-checkin",
            json=checkin_payload,
            headers=headers,
        )
        assert chk_2.status_code == 200
        assert chk_2.json()["idempotent_replay"] is True
        assert chk_2.json()["log_id"] == chk_1.json()["log_id"]

        # 5. 下午再次上报体征 -> 今日已完赛防篡改保护生效
        afternoon_resp = await api_client.post(
            "/api/v1/telemetry/daily-adapt",
            json={
                "source": "apple_watch",
                "local_date": target_date.isoformat(),
                "hrv": 35.0,
                "rhr": 72,
                "sleep_hours": 5.0,
            },
            headers=headers,
        )
        assert afternoon_resp.status_code == 200
        afternoon_data = afternoon_resp.json()
        assert afternoon_data["already_completed_today"] is True
        assert afternoon_data["plan_adjusted"] is False
    finally:
        await _cleanup_phase3_test_user(user_id)


async def test_weekly_adaptation_gates_and_clamped_tdee_update(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"p3_week_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}
    eval_date = date(2026, 5, 17)

    try:
        plan_id = await _seed_user_with_plan(
            user_id, is_sandbox=True, tdee_target=2100.0, bmr=1680.0
        )

        # 预置 14 天平台期体重（75.0kg）与仅 rough 粗略饮食记录
        async with AsyncSessionLocal() as session:
            for offset in (13, 10, 6, 4, 2, 0):
                await upsert_biometric_log(
                    session,
                    user_id=user_id,
                    local_date=eval_date - timedelta(days=offset),
                    data=BiometricInput(source="apple_watch", weight_kg=75.0),
                )
            for offset in range(5):
                await insert_diet_log(
                    session,
                    user_id=user_id,
                    local_date=eval_date - timedelta(days=offset),
                    meal_type="lunch",
                    logging_precision="rough",
                    calories=700.0,
                    protein_g=35.0,
                    carbs_g=80.0,
                    fat_g=20.0,
                    items=[
                        MealFoodEstimate(
                            food_id=None,
                            name="粗略午餐",
                            grams=400.0,
                            calories=700.0,
                            protein_g=35.0,
                            carbs_g=80.0,
                            fat_g=20.0,
                            confidence="baseline",
                        )
                    ],
                    client_request_id=f"rough_{offset}_{uuid4().hex[:6]}",
                )
            await session.commit()

        # 1. <14 天或全 rough 饮食 -> 门控不通过，锁定热量目标
        gate_fail_days = await api_client.post(
            "/api/v1/telemetry/weekly-adapt",
            json={"local_date": eval_date.isoformat(), "history_days": 10},
            headers=headers,
        )
        assert gate_fail_days.status_code == 200
        assert gate_fail_days.json()["tdee_gate_passed"] is False
        assert gate_fail_days.json()["tdee_adjusted"] is False

        gate_fail_rough = await api_client.post(
            "/api/v1/telemetry/weekly-adapt",
            json={"local_date": eval_date.isoformat(), "history_days": 14},
            headers=headers,
        )
        assert gate_fail_rough.status_code == 200
        assert gate_fail_rough.json()["tdee_gate_passed"] is False
        assert gate_fail_rough.json()["tdee_adjusted"] is False

        # 2. 补充近 7 天 5 天 fine 精记饮食（71% >= 70%）-> 通过三重门控且限幅 ±150 kcal
        async with AsyncSessionLocal() as session:
            for offset in range(5):
                await insert_diet_log(
                    session,
                    user_id=user_id,
                    local_date=eval_date - timedelta(days=offset),
                    meal_type="dinner",
                    logging_precision="fine",
                    calories=600.0,
                    protein_g=45.0,
                    carbs_g=65.0,
                    fat_g=15.0,
                    items=[
                        MealFoodEstimate(
                            food_id="chicken_breast",
                            name="去皮鸡胸肉（熟）",
                            grams=150.0,
                            calories=247.5,
                            protein_g=46.5,
                            carbs_g=0.0,
                            fat_g=5.4,
                            confidence="high",
                        )
                    ],
                    client_request_id=f"fine_{offset}_{uuid4().hex[:6]}",
                )
            await session.commit()

        pass_resp = await api_client.post(
            "/api/v1/telemetry/weekly-adapt",
            json={
                "local_date": eval_date.isoformat(),
                "history_days": 14,
                "apply_update": True,
            },
            headers=headers,
        )
        assert pass_resp.status_code == 200
        pass_data = pass_resp.json()
        assert pass_data["tdee_gate_passed"] is True
        assert pass_data["tdee_adjusted"] is True
        delta = pass_data["new_tdee_target"] - pass_data["previous_tdee_target"]
        assert -150.0 <= delta <= 150.0
        assert delta == pytest.approx(-150.0, abs=0.1)

        async with AsyncSessionLocal() as session:
            plan_row = (
                await session.execute(select(ActivePlan).where(ActivePlan.id == plan_id))
            ).scalar_one()
            assert plan_row.plan_version == 2
            assert float(plan_row.tdee_target or 0) == pytest.approx(1950.0, abs=0.1)
    finally:
        await _cleanup_phase3_test_user(user_id)


async def test_proactive_heartbeat_auth_quiet_hours_and_cooldown(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = f"usr_hb_{uuid4().hex[:8]}"
    cron_secret = f"cron_secret_{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "cron_secret", SecretStr(cron_secret))

    try:
        await _seed_user_with_plan(user_id, is_sandbox=False, day_index=1)

        # 1. 缺失或错误密钥 -> 401 / 1002
        unauth_1 = await api_client.post("/api/v1/cron/heartbeat", json={"user_ids": [user_id]})
        assert unauth_1.status_code == 401
        assert unauth_1.json()["code"] == 1002

        unauth_2 = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={"user_ids": [user_id]},
            headers={"X-Cron-Secret": "wrong-secret"},
        )
        assert unauth_2.status_code == 401
        assert unauth_2.json()["code"] == 1002

        # 2. 当地 23:00 静默窗口（UTC 15:00）-> 跳过静默且 0 发送
        quiet_resp = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={
                "now_utc": "2026-05-04T15:00:00Z",
                "user_ids": [user_id],
            },
            headers={"X-Cron-Secret": cron_secret},
        )
        assert quiet_resp.status_code == 200
        quiet_data = quiet_resp.json()
        assert quiet_data["skipped_quiet_hours"] == 1
        assert quiet_data["notifications_sent"] == 0

        # 3. 当地 09:00（UTC 01:00）周一训练日且当日尚无体征 -> 触发 morning_checkin 推送
        day_resp = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={
                "now_utc": "2026-05-04T01:00:00Z",
                "user_ids": [user_id],
            },
            headers={"X-Cron-Secret": cron_secret},
        )
        assert day_resp.status_code == 200
        day_data = day_resp.json()
        assert day_data["notifications_sent"] >= 1
        assert any(
            evt["event_type"] == "morning_checkin" and evt["sent"] is True
            for evt in day_data["events"]
        )

        # 4. 立即二次触发 -> 命中 24h 冷却去重
        repeat_resp = await api_client.post(
            "/api/v1/cron/heartbeat",
            json={
                "now_utc": "2026-05-04T01:05:00Z",
                "user_ids": [user_id],
            },
            headers={"X-Cron-Secret": cron_secret},
        )
        assert repeat_resp.status_code == 200
        repeat_data = repeat_resp.json()
        assert repeat_data["skipped_cooldown"] >= 1
        assert repeat_data["notifications_sent"] == 0
    finally:
        await _cleanup_phase3_test_user(user_id)


async def test_single_window_chat_message_and_memories(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"p3_chat_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}

    try:
        await _seed_user_with_plan(user_id, is_sandbox=True, tdee_target=1900.0)

        # 1. #telemetry 体征指令
        tele_resp = await api_client.post(
            "/api/v1/chat/message",
            json={"text": "#telemetry sleep=6.5 hrv=42 rhr=64 weight=75.2"},
            headers=headers,
        )
        assert tele_resp.status_code == 200
        tele_data = tele_resp.json()
        assert tele_data["intent"] == "telemetry"
        assert tele_data["card_type"] == "readiness"
        assert tele_data["card_payload"]["readiness"]["score"] >= 0

        # 2. 今日预算查询
        budget_resp = await api_client.post(
            "/api/v1/chat/message",
            json={"text": "今天还能吃多少"},
            headers=headers,
        )
        assert budget_resp.status_code == 200
        budget_data = budget_resp.json()
        assert budget_data["intent"] == "budget_query"
        assert budget_data["card_type"] == "budget"
        assert "1900" in budget_data["text"]

        # 3. 长期记忆沉淀 + GET /api/v1/telemetry/memories 验证落库
        mem_resp = await api_client.post(
            "/api/v1/chat/message",
            json={"text": "记住我不爱吃香菜"},
            headers=headers,
        )
        assert mem_resp.status_code == 200
        mem_data = mem_resp.json()
        assert mem_data["intent"] == "memory_saved"
        assert "香菜" in mem_data["text"]

        list_resp = await api_client.get("/api/v1/telemetry/memories", headers=headers)
        assert list_resp.status_code == 200
        memories = list_resp.json()
        assert len(memories) >= 1
        assert memories[0]["category"] == "food_preference"
        assert "香菜" in memories[0]["content"]
    finally:
        await _cleanup_phase3_test_user(user_id)


# =============================================================================
# 3. P0 飞书主链路回归测试（独立事件循环、消息去重、预览缓存与卡片按钮回调）
# =============================================================================

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeFeishuAdapter(FeishuChannelAdapter):
    """零网络依赖的飞书适配器测试替身，完整记录发卡与 Patch 行为。"""

    def __init__(self, *, owner_open_id: str = "", is_sandbox: bool = True) -> None:
        self.app_id = "cli_test_fake"
        self._app_secret = "secret_test_fake"
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self.reactions: list[tuple[str, str]] = []
        self._seq = 0

    async def add_message_reaction(
        self,
        message_id: str,
        emoji_type: str = "EYES",
    ) -> bool:
        self.reactions.append((message_id, emoji_type))
        return True

    async def send_text(self, target_id: str, text: str) -> str | None:
        self._seq += 1
        return f"om_txt_{self._seq}_{uuid4().hex[:6]}"

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        self._seq += 1
        msg_id = f"om_card_{self._seq}_{uuid4().hex[:6]}"
        self.sent_cards.append((target_id, msg_id, card))
        return msg_id

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        self.updated_cards.append((message_id, card))
        return True

    async def download_image_resource(self, message_id: str, image_key: str) -> bytes | None:
        return _TINY_PNG


async def test_bind_ws_event_loop_isolates_from_running_main_loop() -> None:
    """回归测试：在运行中的主循环导入 lark_oapi.ws.client 后，子线程必须切换为独立未运行 loop。"""
    import lark_oapi.ws.client as ws_mod

    main_loop = asyncio.get_running_loop()
    original_loop = ws_mod.loop
    ws_mod.loop = main_loop  # 模拟在 uvicorn lifespan 主循环内首次导入时的污染状态
    bound_holder: dict[str, Any] = {}

    def _worker() -> None:
        new_loop = _bind_ws_event_loop()
        bound_holder["returned"] = new_loop
        bound_holder["module_loop"] = ws_mod.loop
        bound_holder["is_running"] = ws_mod.loop.is_running()

    try:
        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()

        new_loop = bound_holder["returned"]
        assert bound_holder["module_loop"] is new_loop
        assert new_loop is not main_loop
        assert bound_holder["is_running"] is False
    finally:
        created = bound_holder.get("returned")
        if isinstance(created, asyncio.AbstractEventLoop) and not created.is_closed():
            created.close()
        ws_mod.loop = original_loop


async def test_feishu_message_dedup_and_preview_cache() -> None:
    """同一 message_id 重投必须去重；餐食拍照预览必须按卡片 message_id 写入服务端缓存。"""
    suffix = uuid4().hex[:8]
    open_id = f"ou_dedup_{suffix}"
    user_id = f"feishu_{open_id}"
    incoming_msg_id = f"om_in_{suffix}"
    adapter = _FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
    card_msg_id: str | None = None

    try:
        first_reply = await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=incoming_msg_id,
            text="",
            image_key="img_v3_test_key",
        )
        assert first_reply is not None
        assert first_reply.card_type == "diet_preview"
        assert len(adapter.reactions) == 1
        assert len(adapter.sent_cards) == 1
        assert len(adapter.updated_cards) == 0
        card_msg_id = adapter.sent_cards[0][1]

        # 验证服务端预览缓存已写入 event_idempotency_logs
        async with AsyncSessionLocal() as session:
            cached = await session.get(EventIdempotencyLog, f"feishu_diet_preview:{card_msg_id}")
            assert cached is not None
            assert cached.response_snapshot["meal_type"] == first_reply.card_payload["meal_type"]
            assert len(cached.response_snapshot["items"]) >= 1

        # 相同 message_id 重复投递：直接跳过，不再发占位卡或二次调用模型
        second_reply = await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=incoming_msg_id,
            text="",
            image_key="img_v3_test_key",
        )
        assert second_reply is None
        assert len(adapter.reactions) == 1
        assert len(adapter.sent_cards) == 1
        assert len(adapter.updated_cards) == 0
    finally:
        async with AsyncSessionLocal() as session:
            keys = [f"feishu_msg:{incoming_msg_id}"]
            if card_msg_id:
                keys.append(f"feishu_diet_preview:{card_msg_id}")
            await session.execute(
                delete(EventIdempotencyLog).where(EventIdempotencyLog.idempotency_key.in_(keys))
            )
            await session.commit()
        await _cleanup_phase3_test_user(user_id)


async def test_feishu_card_action_callbacks_confirm_discard_readiness_and_guards() -> None:
    """覆盖卡片回调全链路：确认入账+幂等、放弃、准备度选择、非主人拦截、缓存缺失与 Toast。"""
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

    suffix = uuid4().hex[:8]
    owner_open_id = f"ou_owner_{suffix}"
    user_id = f"feishu_{owner_open_id}"
    incoming_msg_id = f"om_photo_{suffix}"
    discard_msg_id = f"om_discard_{suffix}"
    readiness_msg_id = f"om_ready_{suffix}"
    stranger_msg_id = f"om_stranger_{suffix}"
    missing_msg_id = f"om_missing_{suffix}"
    callback_msg_id = f"om_cb_{suffix}"

    adapter = _FakeFeishuAdapter(owner_open_id=owner_open_id, is_sandbox=True)
    card_msg_id: str | None = None

    try:
        await _seed_user_with_plan(user_id, is_sandbox=True, tdee_target=2000.0)

        # 1. 先发送一张餐食图片，生成预览卡片并写入服务端预览缓存
        preview_reply = await adapter.handle_feishu_message_async(
            open_id=owner_open_id,
            message_id=incoming_msg_id,
            text="",
            image_key="img_v3_lunch",
        )
        assert preview_reply is not None and preview_reply.card_type == "diet_preview"
        card_msg_id = adapter.sent_cards[0][1]

        # 2. 确认入账（首次）+ 重复回调（幂等）-> 严格只写入 1 条 diet_log
        confirmed_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=card_msg_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert confirmed_card is not None
        assert "已入账" in confirmed_card.markdown_body
        assert "今日剩余预算" in confirmed_card.markdown_body
        assert confirmed_card.actions == []
        assert adapter.updated_cards[-1] == (card_msg_id, confirmed_card)

        updates_after_first = len(adapter.updated_cards)
        dup_result = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=card_msg_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert dup_result is None
        assert len(adapter.updated_cards) == updates_after_first

        async with AsyncSessionLocal() as session:
            logs_res = await session.execute(select(DietLog).where(DietLog.user_id == user_id))
            diet_logs = list(logs_res.scalars().all())
            assert len(diet_logs) == 1
            assert diet_logs[0].client_request_id == card_msg_id

        # 3. 放弃本次记录 -> Patch 收口且不新增 diet_log
        discard_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=discard_msg_id,
            action_id="diet_discard_meal",
            value={"action_id": "diet_discard_meal"},
        )
        assert discard_card is not None
        assert "已放弃本次记录" in discard_card.markdown_body
        assert discard_card.actions == []

        # 4. 准备度选择 -> 记录到幂等表并 Patch 收口去掉按钮
        readiness_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=readiness_msg_id,
            action_id="readiness_accept_deload",
            value={"action_id": "readiness_accept_deload", "local_date": "2026-05-04"},
        )
        assert readiness_card is not None
        assert "已选择：接受降载" in readiness_card.markdown_body
        assert readiness_card.actions == []
        async with AsyncSessionLocal() as session:
            choice_row = await session.get(
                EventIdempotencyLog,
                f"feishu_card_action:{readiness_msg_id}",
            )
            assert choice_row is not None
            assert choice_row.response_snapshot["choice"] == "接受降载"

        # 5. 非主人回调被忽略（异步入口 + 同步事件分发器双层防线）
        updates_before_stranger = len(adapter.updated_cards)
        stranger_res = await adapter.handle_card_action_async(
            open_id="ou_stranger_intruder",
            open_message_id=stranger_msg_id,
            action_id="readiness_keep_plan",
            value={"action_id": "readiness_keep_plan"},
        )
        assert stranger_res is None
        assert len(adapter.updated_cards) == updates_before_stranger

        handler = _build_feishu_event_handler(
            asyncio.get_running_loop(),
            adapter,
            owner_open_id=owner_open_id,
        )
        processor = handler._callback_processor_map["p2.card.action.trigger"]

        stranger_evt = P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": "ou_stranger_intruder"},
                    "context": {"open_message_id": stranger_msg_id},
                    "action": {"value": {"action_id": "readiness_keep_plan"}},
                }
            }
        )
        stranger_resp = processor.do(stranger_evt)
        assert stranger_resp.toast is not None
        assert stranger_resp.toast.type == "warning"

        owner_evt = P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": owner_open_id},
                    "context": {"open_message_id": callback_msg_id},
                    "action": {"value": {"action_id": "diet_discard_meal"}},
                }
            }
        )
        owner_resp = processor.do(owner_evt)
        assert owner_resp.toast is not None
        assert owner_resp.toast.type == "info"
        assert "已收到" in (owner_resp.toast.content or "")
        # 等待已投递回主循环的协程完成，便于随后统一清理
        await asyncio.sleep(0.1)

        # 6. 缓存缺失 -> Patch 为过期提示且不新增 diet_log
        expired_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=missing_msg_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert expired_card is not None
        assert "预览已过期，请重新拍照" in expired_card.markdown_body
        assert expired_card.actions == []

        async with AsyncSessionLocal() as session:
            logs_res = await session.execute(select(DietLog).where(DietLog.user_id == user_id))
            assert len(list(logs_res.scalars().all())) == 1
    finally:
        async with AsyncSessionLocal() as session:
            keys = [
                f"feishu_msg:{incoming_msg_id}",
                f"feishu_card_action:{discard_msg_id}",
                f"feishu_card_action:{readiness_msg_id}",
                f"feishu_card_action:{stranger_msg_id}",
                f"feishu_card_action:{missing_msg_id}",
                f"feishu_card_action:{callback_msg_id}",
            ]
            if card_msg_id:
                keys.append(f"feishu_diet_preview:{card_msg_id}")
                keys.append(f"feishu_card_action:{card_msg_id}")
            await session.execute(
                delete(EventIdempotencyLog).where(EventIdempotencyLog.idempotency_key.in_(keys))
            )
            await session.commit()
        await _cleanup_phase3_test_user(user_id)


async def test_feishu_card_action_confirm_failure_preserves_buttons_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """confirm_meal_service 抛错时应 Patch 橙色失败卡并保留双按钮，恢复后重试可恰好入账 1 条。"""
    suffix = uuid4().hex[:8]
    owner_open_id = f"ou_retry_{suffix}"
    user_id = f"feishu_{owner_open_id}"
    incoming_msg_id = f"om_retry_in_{suffix}"
    adapter = _FakeFeishuAdapter(owner_open_id=owner_open_id, is_sandbox=True)
    card_msg_id: str | None = None

    async def _failing_confirm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("模拟入账/再平衡服务临时故障")

    try:
        await _seed_user_with_plan(user_id, is_sandbox=True, tdee_target=2100.0)

        preview_reply = await adapter.handle_feishu_message_async(
            open_id=owner_open_id,
            message_id=incoming_msg_id,
            text="",
            image_key="img_v3_retry",
        )
        assert preview_reply is not None and preview_reply.card_type == "diet_preview"
        card_msg_id = adapter.sent_cards[0][1]

        # 1. 注入故障：回调不得抛未捕获异常，Patch 橙色失败卡且保留「确认入账 / 放弃」两按钮
        monkeypatch.setattr("app.channels.feishu.confirm_meal_service", _failing_confirm)
        failed_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=card_msg_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert failed_card is not None
        assert failed_card.theme == "orange"
        assert "处理失败，请稍后重试" in failed_card.markdown_body
        assert [a.label for a in failed_card.actions] == ["确认入账", "放弃"]
        assert [a.action_id for a in failed_card.actions] == [
            "diet_confirm_meal",
            "diet_discard_meal",
        ]
        assert adapter.updated_cards[-1] == (card_msg_id, failed_card)

        async with AsyncSessionLocal() as session:
            action_row = await session.get(EventIdempotencyLog, f"feishu_card_action:{card_msg_id}")
            assert action_row is None
            logs_res = await session.execute(select(DietLog).where(DietLog.user_id == user_id))
            assert len(list(logs_res.scalars().all())) == 0

        # 2. 恢复正常后再次点击「确认入账」：成功入账且恰好 1 条 diet_log，收口去掉按钮
        monkeypatch.undo()
        ok_card = await adapter.handle_card_action_async(
            open_id=owner_open_id,
            open_message_id=card_msg_id,
            action_id="diet_confirm_meal",
            value={"action_id": "diet_confirm_meal"},
        )
        assert ok_card is not None
        assert ok_card.theme == "green"
        assert "已入账" in ok_card.markdown_body
        assert ok_card.actions == []

        async with AsyncSessionLocal() as session:
            action_row = await session.get(EventIdempotencyLog, f"feishu_card_action:{card_msg_id}")
            assert action_row is not None
            logs_res = await session.execute(select(DietLog).where(DietLog.user_id == user_id))
            assert len(list(logs_res.scalars().all())) == 1
    finally:
        async with AsyncSessionLocal() as session:
            keys = [f"feishu_msg:{incoming_msg_id}"]
            if card_msg_id:
                keys.append(f"feishu_diet_preview:{card_msg_id}")
                keys.append(f"feishu_card_action:{card_msg_id}")
            await session.execute(
                delete(EventIdempotencyLog).where(EventIdempotencyLog.idempotency_key.in_(keys))
            )
            await session.commit()
        await _cleanup_phase3_test_user(user_id)
