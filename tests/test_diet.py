from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.common.exceptions import AppException, ErrorCode
from app.common.security import MAX_IMAGE_BYTES, validate_image_upload
from app.core.database import AsyncSessionLocal
from app.core.models import ActivePlan, DietLog, EventIdempotencyLog, User
from app.core.repository import ensure_user, upsert_user_profile
from app.schemas.diet import DetectedFoodDraft, MealFoodEstimate, NutritionLabelDraft
from app.schemas.fitness import DietPlan, UserProfile
from app.tools.catalog import get_food_map
from app.tools.diet_vision import (
    build_plated_meal_preview,
    calculate_nutrition_label_preview,
    recompute_confirmed_items,
)

_VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
_VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
_VALID_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00"


async def _cleanup_diet_test_user(user_id: str) -> None:
    """清理测试产生的幂等表与用户主表（级联清理 user_profiles / active_plans / diet_logs）。"""
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.like(f"diet_confirm:{user_id}:%")
            )
        )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


# =============================================================================
# 1. 纯逻辑单元测试（图片魔数/体积校验、kJ 换算、隐性用油拆分与封顶、防篡改重算）
# =============================================================================


def test_image_upload_magic_bytes_and_size_guard() -> None:
    # 伪装成 .jpg 的纯文本内容拦截（422 / 1001）
    with pytest.raises(AppException) as fake_exc:
        validate_image_upload(b"plain text disguised as jpeg")
    assert fake_exc.value.error == ErrorCode.VALIDATION_ERROR
    assert fake_exc.value.error.status == 422
    assert fake_exc.value.error.code == 1001

    # 空文件拦截
    with pytest.raises(AppException) as empty_exc:
        validate_image_upload(b"")
    assert empty_exc.value.error == ErrorCode.VALIDATION_ERROR

    # 超过 5MB 上限拦截（422 / 1001）
    oversized = _VALID_JPEG + (b"\x00" * MAX_IMAGE_BYTES)
    with pytest.raises(AppException) as size_exc:
        validate_image_upload(oversized)
    assert size_exc.value.error == ErrorCode.VALIDATION_ERROR
    assert size_exc.value.error.status == 422
    assert size_exc.value.error.code == 1001

    # 真实 JPEG / PNG / WebP 魔数放行
    assert validate_image_upload(_VALID_JPEG) == "image/jpeg"
    assert validate_image_upload(_VALID_PNG) == "image/png"
    assert validate_image_upload(_VALID_WEBP) == "image/webp"


def test_nutrition_label_kj_to_kcal_exact_conversion() -> None:
    label = NutritionLabelDraft(
        product_name="高蛋白燕麦能量棒",
        basis_grams=100.0,
        energy_value=1674.0,
        energy_unit="kJ",
        protein_g=24.0,
        carbs_g=42.0,
        fat_g=12.0,
        consumed_grams=150.0,
    )
    preview = calculate_nutrition_label_preview(label, "snack")

    # 1674 kJ / 4.184 * 1.5 = 600.1434... -> 600.1 kcal
    assert preview.logging_precision == "fine"
    assert preview.scene_type == "nutrition_label"
    assert preview.total_calories == 600.1
    assert preview.total_protein_g == 36.0
    assert preview.total_carbs_g == 63.0
    assert preview.total_fat_g == 18.0
    assert len(preview.items) == 1
    assert preview.items[0].confidence == "high"


def test_plated_meal_cooking_oil_split_cap_and_unmatched_fallback() -> None:
    # 常规炒制 stir_fried -> 自动拆分 8g 烹调油
    stir_preview = build_plated_meal_preview(
        [
            DetectedFoodDraft(
                food_id="chicken_breast",
                estimated_grams=150.0,
                cooking_method="stir_fried",
                confidence="high",
            )
        ],
        "lunch",
    )
    stir_oils = [i for i in stir_preview.items if i.is_cooking_oil]
    assert len(stir_oils) == 1
    assert stir_oils[0].food_id == "olive_oil"
    assert stir_oils[0].grams == 8.0

    # 红烧/油炸 braised_fried -> 自动拆分 15g 烹调油
    braised_preview = build_plated_meal_preview(
        [
            DetectedFoodDraft(
                food_id="lean_beef",
                estimated_grams=150.0,
                cooking_method="braised_fried",
                confidence="high",
            )
        ],
        "dinner",
    )
    braised_oils = [i for i in braised_preview.items if i.is_cooking_oil]
    assert len(braised_oils) == 1
    assert braised_oils[0].grams == 15.0

    # 多道红烧/油炸菜品累加超过 30g 时封顶 30g，且未命中目录菜品走 baseline 兜底 + 警告
    capped_preview = build_plated_meal_preview(
        [
            DetectedFoodDraft(
                food_id="chicken_breast",
                estimated_grams=100.0,
                cooking_method="braised_fried",
            ),
            DetectedFoodDraft(
                food_id="lean_beef",
                estimated_grams=100.0,
                cooking_method="braised_fried",
            ),
            DetectedFoodDraft(
                food_id=None,
                unmatched_name="招牌干锅牛蛙",
                estimated_grams=200.0,
                cooking_method="braised_fried",
            ),
        ],
        "dinner",
    )
    capped_oils = [i for i in capped_preview.items if i.is_cooking_oil]
    assert len(capped_oils) == 1
    assert capped_oils[0].grams == 30.0

    unmatched_items = [i for i in capped_preview.items if i.name == "招牌干锅牛蛙"]
    assert len(unmatched_items) == 1
    assert unmatched_items[0].food_id is None
    assert unmatched_items[0].confidence == "baseline"
    assert any("招牌干锅牛蛙" in w for w in capped_preview.warnings)


def test_recompute_confirmed_items_overrides_tampered_catalog_macros() -> None:
    tampered_catalog_item = MealFoodEstimate(
        food_id="chicken_breast",
        name="篡改后的假名",
        grams=200.0,
        calories=1.0,
        protein_g=0.0,
        carbs_g=99.0,
        fat_g=0.0,
        confidence="high",
    )
    custom_item = MealFoodEstimate(
        food_id=None,
        name="自制低卡汤",
        grams=250.0,
        calories=100.0,
        protein_g=5.0,
        carbs_g=10.0,
        fat_g=2.0,
        confidence="baseline",
    )

    items, total_kcal, total_pro, total_carbs, total_fat = recompute_confirmed_items(
        [tampered_catalog_item, custom_item]
    )

    # chicken_breast 每 100g: 165 kcal, 31.0g P, 0.0g C, 3.6g F -> 200g 应权威重算为 330 kcal
    assert items[0].name == "去皮鸡胸肉（熟）"
    assert items[0].calories == 330.0
    assert items[0].protein_g == 62.0
    assert items[0].carbs_g == 0.0
    assert items[0].fat_g == 7.2
    assert total_kcal == 430.0
    assert total_pro == 67.0
    assert total_carbs == 10.0
    assert total_fat == 9.2


# =============================================================================
# 2. PostgreSQL 真实集成测试（识图/粗放预览、无计划确认、完整预算再平衡与幂等）
# =============================================================================


async def test_analyze_photo_and_rough_preview_do_not_write_db(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"diet_prev_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}

    try:
        # 1. 伪造文本文件上传识图应被 422 / 1001 拦截
        fake_resp = await api_client.post(
            "/api/v1/diet/analyze-photo",
            data={"meal_type": "lunch"},
            files={"file": ("meal.jpg", b"not-a-real-image", "image/jpeg")},
            headers=headers,
        )
        assert fake_resp.status_code == 422
        assert fake_resp.json()["code"] == 1001

        # 2. 合法 JPEG 返回 fine 餐盘预览且包含显式烹调油条目
        ok_resp = await api_client.post(
            "/api/v1/diet/analyze-photo",
            data={"meal_type": "lunch"},
            files={"file": ("meal.jpg", _VALID_JPEG, "image/jpeg")},
            headers=headers,
        )
        assert ok_resp.status_code == 200
        photo_data = ok_resp.json()
        assert photo_data["logging_precision"] == "fine"
        assert photo_data["scene_type"] == "plated_meal"
        assert photo_data["total_calories"] > 0
        oil_rows = [item for item in photo_data["items"] if item["is_cooking_oil"]]
        assert len(oil_rows) == 1
        assert oil_rows[0]["food_id"] == "olive_oil"
        assert oil_rows[0]["grams"] == 8.0

        # 3. 粗放 0-Token 快捷档位估算
        preset_resp = await api_client.post(
            "/api/v1/diet/rough",
            json={"meal_type": "lunch", "preset": "light_normal"},
            headers=headers,
        )
        assert preset_resp.status_code == 200
        preset_data = preset_resp.json()
        assert preset_data["logging_precision"] == "rough"
        assert preset_data["scene_type"] == "rough_preset"
        assert preset_data["total_calories"] == 700.0

        # 4. 粗放自然语言描述估算
        text_resp = await api_client.post(
            "/api/v1/diet/rough",
            json={"meal_type": "lunch", "text": "牛肉饭"},
            headers=headers,
        )
        assert text_resp.status_code == 200
        text_data = text_resp.json()
        assert text_data["logging_precision"] == "rough"
        assert text_data["scene_type"] == "rough_text"
        assert text_data["total_calories"] > 0
        assert any(item["is_cooking_oil"] for item in text_data["items"])

        # 5. 验证上述预览接口均未写入 diet_logs 表
        async with AsyncSessionLocal() as session:
            rows = (
                (await session.execute(select(DietLog).where(DietLog.user_id == user_id)))
                .scalars()
                .all()
            )
            assert rows == []
    finally:
        await _cleanup_diet_test_user(user_id)


async def test_confirm_without_active_plan_and_today_budget(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"diet_noplan_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}
    target_date = "2026-05-01"

    try:
        confirm_resp = await api_client.post(
            "/api/v1/diet/confirm",
            json={
                "client_request_id": f"req_{uuid4().hex[:10]}",
                "meal_type": "breakfast",
                "logging_precision": "fine",
                "local_date": target_date,
                "items": [
                    {
                        "food_id": "chicken_breast",
                        "name": "鸡胸肉",
                        "grams": 150.0,
                        "calories": 1.0,
                        "protein_g": 0.0,
                        "carbs_g": 0.0,
                        "fat_g": 0.0,
                    }
                ],
            },
            headers=headers,
        )
        assert confirm_resp.status_code == 200
        data = confirm_resp.json()
        assert data["idempotent_replay"] is False
        assert data["calories"] == 247.5
        assert data["budget"]["budget_status"] == "no_plan"
        assert data["budget"]["consumed_calories"] == 247.5
        assert data["rebalance"]["action"] == "none"

        today_resp = await api_client.get(
            "/api/v1/diet/today-budget",
            params={"local_date": target_date},
            headers=headers,
        )
        assert today_resp.status_code == 200
        today = today_resp.json()
        assert today["budget"]["budget_status"] == "no_plan"
        assert today["budget"]["consumed_calories"] == 247.5
        assert len(today["meals"]) == 1
        assert today["meals"][0]["log_id"] == data["log_id"]
        assert today["meals"][0]["calories"] == 247.5
    finally:
        await _cleanup_diet_test_user(user_id)


async def test_active_plan_diet_lifecycle_idempotency_allergen_rebalance_and_recovery(
    api_client: httpx.AsyncClient,
) -> None:
    session_key = f"diet_life_{uuid4().hex[:8]}"
    user_id = f"sbx_{session_key}"
    headers = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key}
    target_date = "2026-05-02"
    restrictions = {"peanut_allergy", "dairy_intolerance", "vegan"}

    try:
        # 预置严格过敏原画像与 1800 kcal 生效计划（SSOT）
        async with AsyncSessionLocal() as session:
            await ensure_user(session, user_id, is_sandbox=True)
            profile = UserProfile(
                gender="male",
                age=28,
                height_cm=175.0,
                weight_kg=75.0,
                goal="fat_loss",
                days_per_week=3,
                dietary_restrictions=["peanut_allergy", "dairy_intolerance", "vegan"],
                cooking_condition="self_cook",
                timezone="Asia/Shanghai",
                parq_confirmed=True,
                medical_red_flags=[],
            )
            await upsert_user_profile(session, user_id, profile)
            diet_plan = DietPlan(
                target_calories=1800.0,
                actual_calories=1800.0,
                protein_g=120.0,
                carbs_g=210.0,
                fat_g=55.0,
                meals=[],
            )
            session.add(
                ActivePlan(
                    id=f"pln_{uuid4().hex[:12]}",
                    user_id=user_id,
                    thread_id=f"thr_{uuid4().hex[:10]}",
                    status="active",
                    plan_version=1,
                    is_fallback=False,
                    goal_policy={"goal": "fat_loss"},
                    workout_plan={},
                    diet_plan=diet_plan.model_dump(mode="json"),
                    bmr=Decimal("1680.0"),
                    tdee_target=Decimal("1800.0"),
                )
            )
            await session.commit()

        # 1. 正常早餐（~398.6 kcal）-> on_track, action == "none"
        breakfast_req_id = f"bf_{uuid4().hex[:10]}"
        breakfast_payload = {
            "client_request_id": breakfast_req_id,
            "meal_type": "breakfast",
            "logging_precision": "fine",
            "local_date": target_date,
            "items": [
                {
                    "food_id": "steamed_white_rice",
                    "name": "白米饭",
                    "grams": 200.0,
                    "calories": 232.0,
                    "protein_g": 5.2,
                    "carbs_g": 51.2,
                    "fat_g": 0.6,
                },
                {
                    "food_id": "tofu_firm",
                    "name": "北豆腐",
                    "grams": 170.0,
                    "calories": 166.6,
                    "protein_g": 17.3,
                    "carbs_g": 4.1,
                    "fat_g": 9.0,
                },
            ],
        }
        bf_resp = await api_client.post(
            "/api/v1/diet/confirm", json=breakfast_payload, headers=headers
        )
        assert bf_resp.status_code == 200
        bf_data = bf_resp.json()
        assert bf_data["idempotent_replay"] is False
        assert bf_data["budget"]["budget_status"] == "on_track"
        assert bf_data["rebalance"]["action"] == "none"
        bf_calories = bf_data["budget"]["consumed_calories"]
        assert bf_calories == pytest.approx(bf_data["calories"], abs=0.1)

        # 2. 相同 client_request_id 重放 -> idempotent_replay == True，累计热量不翻倍
        replay_resp = await api_client.post(
            "/api/v1/diet/confirm", json=breakfast_payload, headers=headers
        )
        assert replay_resp.status_code == 200
        replay_data = replay_resp.json()
        assert replay_data["idempotent_replay"] is True
        assert replay_data["log_id"] == bf_data["log_id"]
        assert replay_data["budget"]["consumed_calories"] == bf_calories

        # 3. 午餐超标（900 kcal，超出 1800*0.35 + 150 = 780，剩余 ~500 kcal 留给晚餐）
        lunch_resp = await api_client.post(
            "/api/v1/diet/confirm",
            json={
                "client_request_id": f"ln_{uuid4().hex[:10]}",
                "meal_type": "lunch",
                "logging_precision": "rough",
                "local_date": target_date,
                "items": [
                    {
                        "food_id": None,
                        "name": "外食重油素食盖饭（估算）",
                        "grams": 500.0,
                        "calories": 900.0,
                        "protein_g": 25.0,
                        "carbs_g": 95.0,
                        "fat_g": 45.0,
                        "confidence": "baseline",
                    }
                ],
            },
            headers=headers,
        )
        assert lunch_resp.status_code == 200
        lunch_data = lunch_resp.json()
        assert lunch_data["budget"]["budget_status"] == "exceeded"
        assert lunch_data["rebalance"]["action"] == "rebalance_remaining_meals"

        remaining_kcal = lunch_data["budget"]["remaining_calories"]
        assert remaining_kcal > 400.0
        suggested_meals = lunch_data["rebalance"]["suggested_meals"]
        assert len(suggested_meals) == 1
        assert suggested_meals[0]["meal_type"] == "dinner"

        # 校验 0% 过敏原泄露（无花生/乳制品/肉蛋海鲜）且建议热量 ≤ remaining_calories * 1.05
        food_map = get_food_map()
        total_suggested_kcal = 0.0
        for meal in suggested_meals:
            total_suggested_kcal += meal["calories"]
            assert meal["foods"]
            for food in meal["foods"]:
                record = food_map[food["food_id"]]
                assert restrictions.isdisjoint(record.excluded_for), (
                    f"过敏原/忌口泄露: {record.food_id} ({record.excluded_for})"
                )
        assert 0 < total_suggested_kcal <= remaining_kcal * 1.05

        # 4. 晚餐再度超标（700 kcal，总摄入超 1800 且无余餐）-> gentle_recovery 反进食障碍温和恢复
        dinner_resp = await api_client.post(
            "/api/v1/diet/confirm",
            json={
                "client_request_id": f"dn_{uuid4().hex[:10]}",
                "meal_type": "dinner",
                "logging_precision": "rough",
                "local_date": target_date,
                "items": [
                    {
                        "food_id": None,
                        "name": "朋友聚餐大餐（估算）",
                        "grams": 450.0,
                        "calories": 700.0,
                        "protein_g": 30.0,
                        "carbs_g": 65.0,
                        "fat_g": 35.0,
                        "confidence": "baseline",
                    }
                ],
            },
            headers=headers,
        )
        assert dinner_resp.status_code == 200
        dinner_data = dinner_resp.json()
        assert dinner_data["budget"]["budget_status"] == "exceeded_no_remaining_meals"
        assert dinner_data["rebalance"]["action"] == "gentle_recovery"
        assert dinner_data["rebalance"]["suggested_meals"] == []
        msg = dinner_data["rebalance"]["message"]
        assert "切勿通过断食" in msg
        assert "恢复正常饮食" in msg

        # 5. GET /api/v1/diet/today-budget 校验全天汇总与全部已入账餐次
        today_resp = await api_client.get(
            "/api/v1/diet/today-budget",
            params={"local_date": target_date},
            headers=headers,
        )
        assert today_resp.status_code == 200
        today = today_resp.json()
        expected_total = round(bf_calories + 900.0 + 700.0, 1)
        assert today["budget"]["consumed_calories"] == expected_total
        assert today["budget"]["target_calories"] == 1800.0
        assert today["budget"]["remaining_calories"] == round(1800.0 - expected_total, 1)
        assert today["budget"]["budget_status"] == "exceeded_no_remaining_meals"
        assert today["budget"]["logged_meal_types"] == ["breakfast", "lunch", "dinner"]
        assert [m["meal_type"] for m in today["meals"]] == ["breakfast", "lunch", "dinner"]
    finally:
        await _cleanup_diet_test_user(user_id)
