import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, Field

from app.schemas.diet import (
    DetectedFoodDraft,
    NutritionLabelDraft,
    RebalanceMealDraft,
    RoughTextParseDraft,
    VisionMealAnalysisDraft,
)
from app.schemas.fitness import (
    DailyWorkoutDraft,
    DietPlanDraft,
    ExerciseDraft,
    MealDraft,
    MealFoodDraft,
    WorkoutPlanDraft,
)


def _extract_last_content(messages: Any) -> str:
    if isinstance(messages, str):
        return messages
    if isinstance(messages, list) and messages:
        last = messages[-1]
        content = getattr(last, "content", last)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text_parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            if text_parts:
                return "\n".join(text_parts)
        return str(content)
    return ""


def _build_mock_profile_patch(raw_text: str) -> dict[str, Any]:
    """沙盒确定性画像抽取：支持演示完整建档，同时遵守不伪造医疗确认的原则。"""
    text = raw_text.lower()
    injuries = ["knee_pain"] if ("膝" in raw_text or "knee" in text) else []
    equipment = (
        ["barbell", "bench"]
        if ("杠铃" in raw_text or "barbell" in text)
        else (
            ["dumbbell", "yoga_mat"]
            if ("哑铃" in raw_text or "dumbbell" in text)
            else ["bodyweight"]
        )
    )
    goal = (
        "strength"
        if ("力量" in raw_text or "strength" in text)
        else ("hypertrophy" if ("增肌" in raw_text or "hypertrophy" in text) else "fat_loss")
    )
    parq_ok = (
        any(k in raw_text for k in ("无高危", "无病史", "健康", "确认无")) or "healthy" in text
    )
    return {
        "gender": "female" if ("女" in raw_text or "female" in text) else "male",
        "age": 28,
        "height_cm": 175.0,
        "weight_kg": 78.0,
        "goal": goal,
        "days_per_week": 3,
        "equipment": equipment,
        "injuries": injuries,
        "medical_red_flags": [] if parq_ok else None,
        "parq_confirmed": True if parq_ok else None,
        "timezone": "Asia/Shanghai",
        "activity_level": "moderate",
    }


def _build_mock_workout_draft(
    payload: dict[str, Any],
    *,
    simulate_retry: bool,
    always_fail: bool,
) -> WorkoutPlanDraft:
    exercises: list[dict[str, Any]] = payload.get("available_exercises", [])
    evidence: list[dict[str, Any]] = payload.get("evidence_context", [])
    profile: dict[str, Any] = payload.get("profile", {})
    policy: dict[str, Any] = payload.get("goal_policy", {})
    prior_errors: list[dict[str, Any]] = payload.get("prior_errors", [])
    revision_feedback = str(payload.get("revision_feedback") or "").strip()

    days = int(profile.get("days_per_week") or 3)
    min_rest = int(policy.get("min_rest_seconds") or 60)
    goal = policy.get("goal", "fat_loss")
    ev_ids = [e["evidence_id"] for e in evidence[:2]]

    # 故意在首轮触发一次可自愈违规（休息秒数低于下限），演示主教练拦截与定向单边重跑
    should_inject_fault = always_fail or (simulate_retry and not prior_errors)
    rest_seconds = max(15, min_rest - 30) if should_inject_fault else min_rest

    if goal == "strength":
        reps_min, reps_max = 3, 5
    elif goal == "hypertrophy":
        reps_min, reps_max = 8, 12
    else:
        reps_min, reps_max = 10, 12

    day_slots = [1, 3, 5, 6, 2, 4, 7][:days]
    day_slots.sort()

    schedule: list[DailyWorkoutDraft] = []
    per_day = min(3, len(exercises))
    for i, day_idx in enumerate(day_slots):
        picked = [exercises[(i * 2 + j) % len(exercises)] for j in range(per_day)]
        deduped = list({e["exercise_id"]: e for e in picked}.values())
        drafts = [
            ExerciseDraft(
                exercise_id=e["exercise_id"],
                sets=3,
                reps_min=reps_min,
                reps_max=reps_max,
                rest_seconds=rest_seconds,
                coach_note="动作下放 2 秒控制节奏，保持核心稳定。",
            )
            for e in deduped
        ]
        schedule.append(
            DailyWorkoutDraft(
                day_index=day_idx,
                focus=f"Day {day_idx} 综合抗阻训练",
                exercises=drafts,
            )
        )

    summary = "沙盒确定性生成的周训练草案，严格锚定安全动作池与目标策略。"
    if revision_feedback:
        summary = f"{summary}（已结合调整意见：{revision_feedback}）"

    return WorkoutPlanDraft(
        summary=summary,
        weekly_schedule=schedule,
        evidence_ids=ev_ids,
    )


def _build_mock_diet_draft(payload: dict[str, Any]) -> DietPlanDraft:
    foods: list[dict[str, Any]] = payload.get("available_foods", [])
    evidence: list[dict[str, Any]] = payload.get("evidence_context", [])
    tdee_target = float(payload.get("tdee_target") or 1800.0)
    macro_targets: dict[str, Any] = payload.get("macro_targets", {})
    target_protein = float(macro_targets.get("protein_g") or 120.0)
    revision_feedback = str(payload.get("revision_feedback") or "").strip()
    prep_suffix = f"（{revision_feedback[:16]}）" if revision_feedback else ""

    def _pick(cat: str, high_pro: bool = False) -> dict[str, Any] | None:
        matched = [f for f in foods if f.get("category") == cat]
        if not matched:
            return None
        if high_pro:
            matched.sort(key=lambda f: (-float(f["protein_per_100g"]), f["food_id"]))
        return matched[0]

    pro_food = _pick("protein", high_pro=True) or foods[0]
    carb_food = _pick("carbs") or foods[0]
    veg_food = _pick("vegetable")
    fat_food = _pick("fat")

    used_kcal = 0.0
    veg_g = 300.0 if veg_food else 0.0
    if veg_food:
        used_kcal += float(veg_food["kcal_per_100g"]) * (veg_g / 100.0)

    pro_density = float(pro_food["protein_per_100g"]) or 20.0
    pro_g = round(min(650.0, max(120.0, (target_protein * 0.85) / pro_density * 100.0)), 0)
    used_kcal += float(pro_food["kcal_per_100g"]) * (pro_g / 100.0)

    fat_g = 0.0
    if fat_food and float(fat_food["kcal_per_100g"]) > 0 and tdee_target - used_kcal > 150:
        fat_kcal = min(tdee_target * 0.20, (tdee_target - used_kcal) * 0.35)
        fat_g = round(min(85.0, max(5.0, fat_kcal / float(fat_food["kcal_per_100g"]) * 100.0)), 0)
        used_kcal += float(fat_food["kcal_per_100g"]) * (fat_g / 100.0)

    rem_kcal = max(0.0, tdee_target - used_kcal)
    carb_density = float(carb_food["kcal_per_100g"]) or 130.0
    carb_g = round(min(1500.0, max(50.0, rem_kcal / carb_density * 100.0)), 0)

    meals: list[MealDraft] = []
    for meal_type, ratio in (("breakfast", 0.25), ("lunch", 0.40), ("dinner", 0.35)):
        items = [
            MealFoodDraft(
                food_id=pro_food["food_id"],
                grams=round(pro_g * ratio, 1),
                prep_note=f"清烹{prep_suffix}",
            ),
            MealFoodDraft(
                food_id=carb_food["food_id"], grams=round(carb_g * ratio, 1), prep_note="计量"
            ),
        ]
        if veg_food and meal_type in ("lunch", "dinner"):
            items.append(MealFoodDraft(food_id=veg_food["food_id"], grams=150.0, prep_note="白灼"))
        if fat_food and fat_g >= 10 and meal_type == "lunch":
            items.append(MealFoodDraft(food_id=fat_food["food_id"], grams=fat_g, prep_note="佐餐"))
        meals.append(MealDraft(meal_type=meal_type, foods=items))

    return DietPlanDraft(meals=meals, evidence_ids=[e["evidence_id"] for e in evidence[:2]])


def _build_mock_vision_draft(raw_text: str) -> VisionMealAnalysisDraft:
    """沙盒确定性视觉识图草案：默认返回中式成品餐盘，含 label/包装 关键词时返回成分表。"""
    if "label" in raw_text.lower() or "包装" in raw_text:
        return VisionMealAnalysisDraft(
            scene_type="nutrition_label",
            nutrition_label=NutritionLabelDraft(
                product_name="高蛋白燕麦能量棒（示例包装）",
                basis_grams=100.0,
                energy_value=1674.0,
                energy_unit="kJ",
                protein_g=24.0,
                carbs_g=42.0,
                fat_g=12.0,
                consumed_grams=150.0,
            ),
            notes="沙盒模拟营养成分表识别（原始单位 kJ）",
        )

    return VisionMealAnalysisDraft(
        scene_type="plated_meal",
        detected_foods=[
            DetectedFoodDraft(
                food_id="chicken_breast",
                estimated_grams=180.0,
                cooking_method="stir_fried",
                confidence="high",
            ),
            DetectedFoodDraft(
                food_id="steamed_white_rice",
                estimated_grams=200.0,
                cooking_method="steamed_boiled",
                confidence="high",
            ),
            DetectedFoodDraft(
                food_id="broccoli_steamed",
                estimated_grams=120.0,
                cooking_method="steamed_boiled",
                confidence="high",
            ),
        ],
        notes="",
    )


def _build_mock_rough_text_draft(_raw_text: str) -> RoughTextParseDraft:
    """沙盒确定性粗放文本解析草案，严格锚定 data/foods.json。"""
    return RoughTextParseDraft(
        items=[
            DetectedFoodDraft(
                food_id="lean_beef",
                estimated_grams=120.0,
                cooking_method="braised_fried",
                confidence="medium",
            ),
            DetectedFoodDraft(
                food_id="steamed_white_rice",
                estimated_grams=220.0,
                cooking_method="steamed_boiled",
                confidence="medium",
            ),
        ],
        notes="",
    )


def _build_mock_rebalance_draft(payload: dict[str, Any]) -> RebalanceMealDraft:
    """沙盒确定性动态再平衡草案：严格从过敏安全池中优先分配高蛋白低脂组合。"""
    foods: list[dict[str, Any]] = payload.get("available_foods", [])
    if not foods:
        raise ValueError("RebalanceMealDraft 缺少可用的安全食材池 available_foods")

    rem_kcal = max(150.0, float(payload.get("remaining_calories") or 500.0))
    rem_protein = max(15.0, float(payload.get("remaining_protein_g") or 40.0))
    meal_types = payload.get("remaining_meal_types") or ["dinner"]
    meal_count = len(meal_types)

    proteins = [f for f in foods if f.get("category") == "protein"]
    if proteins:
        proteins.sort(
            key=lambda f: (
                -float(f["protein_per_100g"]) / max(float(f["kcal_per_100g"]), 1.0),
                float(f["fat_per_100g"]),
                f["food_id"],
            )
        )
        pro_food = proteins[0]
    else:
        pro_food = foods[0]

    carbs = [f for f in foods if f.get("category") == "carbs"]
    carb_food = carbs[0] if carbs else None

    vegs = [f for f in foods if f.get("category") == "vegetable"]
    veg_food = vegs[0] if vegs else None

    veg_g_per_meal = 0.0
    veg_kcal_total = 0.0
    if veg_food is not None:
        veg_kcal_100 = float(veg_food["kcal_per_100g"])
        for candidate_g in (150.0, 100.0):
            total_v_kcal = veg_kcal_100 * (candidate_g / 100.0) * meal_count
            if total_v_kcal <= rem_kcal * 0.20:
                veg_g_per_meal = candidate_g
                veg_kcal_total = total_v_kcal
                break

    budget_after_veg = max(50.0, rem_kcal - veg_kcal_total)
    pro_density = max(float(pro_food["protein_per_100g"]), 1.0)
    pro_kcal_100 = max(float(pro_food["kcal_per_100g"]), 1.0)

    raw_pro_g = (rem_protein / pro_density) * 100.0
    max_pro_g = (budget_after_veg * 0.95 / pro_kcal_100) * 100.0
    pro_g_total = round(min(max(40.0 * meal_count, raw_pro_g), max_pro_g, 500.0 * meal_count), 1)
    pro_g_total = max(20.0 * meal_count, pro_g_total)

    kcal_used = veg_kcal_total + pro_kcal_100 * (pro_g_total / 100.0)
    kcal_for_carb = max(0.0, rem_kcal - kcal_used)
    carb_g_total = 0.0
    if carb_food is not None and float(carb_food["kcal_per_100g"]) > 0 and kcal_for_carb >= 30.0:
        carb_g_total = round(
            min(800.0 * meal_count, (kcal_for_carb / float(carb_food["kcal_per_100g"])) * 100.0),
            1,
        )

    meals: list[MealDraft] = []
    for meal_type in meal_types:
        items = [
            MealFoodDraft(
                food_id=pro_food["food_id"],
                grams=round(pro_g_total / meal_count, 1),
                prep_note="水煮或少油清煎（高蛋白控脂）",
            )
        ]
        if carb_food is not None and carb_g_total >= 20.0 * meal_count:
            items.append(
                MealFoodDraft(
                    food_id=carb_food["food_id"],
                    grams=round(carb_g_total / meal_count, 1),
                    prep_note="按剩余热量精准控量",
                )
            )
        if veg_food is not None and veg_g_per_meal > 0:
            items.append(
                MealFoodDraft(
                    food_id=veg_food["food_id"],
                    grams=veg_g_per_meal,
                    prep_note="白灼增加饱腹感",
                )
            )
        meals.append(MealDraft(meal_type=meal_type, foods=items))

    return RebalanceMealDraft(
        meals=meals,
        rationale="已结合剩余热量与蛋白质缺口，严格在安全食材池中优先分配高蛋白低脂组合。",
    )


_UNTRUSTED_USER_MSG_RE = re.compile(
    r"<UNTRUSTED_USER_MESSAGE>\s*(.*?)\s*</UNTRUSTED_USER_MESSAGE>",
    re.DOTALL,
)


def _build_mock_free_chat_reply(messages: list[BaseMessage]) -> str:
    """沙盒确定性自由对话回复（遵守医疗边界、不编造数据、不声称已改计划）。"""
    raw = _extract_last_content(messages)
    match = _UNTRUSTED_USER_MSG_RE.search(raw)
    question = (match.group(1) if match else raw).strip()

    if "膝盖内扣" in question:
        return (
            "深蹲出现膝盖内扣通常与臀中肌激活不足或重心偏前有关。"
            "建议热身时先做 2 组弹力带侧步走激活臀外展，"
            "下蹲时主动想象双脚向外旋地、膝盖对准脚尖方向。"
            "如果伴随关节持续疼痛，请先停止负重并咨询医生。"
        )
    if "练腿" in question or "今天" in question:
        return (
            "请先参考上下文中的今日有效课表与恢复状态。"
            "如果今天精力良好且无明显不适，可按原定计划循序渐进完成；"
            "若需要微调今日课表，请通过晨间问候签到卡片或回复「重新生成计划」来调整。"
        )
    return (
        "收到你的问题！作为你的私人教练，建议结合当前课表与近期恢复节奏稳步推进。"
        "如需调整训练或饮食计划，可以通过晨间签到卡片、周日复盘采纳或发送「重新生成计划」完成。"
    )


def _split_deterministic_chunks(text: str, chunk_size: int = 18) -> list[str]:
    if not text:
        return []
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


class FakeStructuredChatModel(BaseChatModel):
    """测试专用的确定性假模型（仅存在于 tests/，生产代码不引用）。

    默认开启 simulate_retry=True：首轮训练草案故意触发一次轻度休息秒数违规，
    真实跑通 HeadCoachValidator 拦截 → Send() 定向单边重跑 → 二轮自愈全过程。
    """

    simulate_retry: bool = True
    always_fail_workout: bool = False
    stream_chunks: list[str] | None = None
    stream_delay_seconds: float = 0.0
    fail_stream: bool = False
    fail_all: bool = False
    recorded_messages: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "pulse-coach-fake-structured"

    def _resolve_reply_text(self, messages: list[BaseMessage]) -> str:
        if self.stream_chunks is not None:
            return "".join(self.stream_chunks)
        return _build_mock_free_chat_reply(messages)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.recorded_messages.append(list(messages))
        if self.fail_all:
            raise RuntimeError("mock upstream llm failure (secret=sk_test_123456)")
        reply = self._resolve_reply_text(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        self.recorded_messages.append(list(messages))
        if self.fail_all or self.fail_stream:
            raise RuntimeError("mock stream transport error (token=secret_abc)")
        chunks = (
            list(self.stream_chunks)
            if self.stream_chunks is not None
            else _split_deterministic_chunks(_build_mock_free_chat_reply(messages))
        )
        for piece in chunks:
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self.recorded_messages.append(list(messages))
        if self.fail_all or self.fail_stream:
            raise RuntimeError("mock async stream error (Bearer secret_xyz)")
        chunks = (
            list(self.stream_chunks)
            if self.stream_chunks is not None
            else _split_deterministic_chunks(_build_mock_free_chat_reply(messages))
        )
        for piece in chunks:
            if self.stream_delay_seconds > 0:
                await asyncio.sleep(self.stream_delay_seconds)
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))

    def with_structured_output(
        self,
        schema: dict[str, Any] | type[BaseModel],
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        def _invoke(messages: Any) -> BaseModel:
            if isinstance(messages, list):
                self.recorded_messages.append(list(messages))
            raw = _extract_last_content(messages)
            if isinstance(schema, type) and schema.__name__ == "UserProfilePatch":
                return schema.model_validate(_build_mock_profile_patch(raw))
            if schema is VisionMealAnalysisDraft:
                return _build_mock_vision_draft(raw)
            if schema is RoughTextParseDraft:
                return _build_mock_rough_text_draft(raw)
            payload = json.loads(raw)
            if schema is WorkoutPlanDraft:
                return _build_mock_workout_draft(
                    payload,
                    simulate_retry=self.simulate_retry,
                    always_fail=self.always_fail_workout,
                )
            if schema is DietPlanDraft:
                return _build_mock_diet_draft(payload)
            if schema is RebalanceMealDraft:
                return _build_mock_rebalance_draft(payload)
            raise ValueError(f"FakeStructuredChatModel 暂不支持目标 Schema: {schema}")

        fn: Callable[[Any], BaseModel] = _invoke
        return RunnableLambda(fn)


class FakeLLMRegistry:
    """测试中替换 `app.core.llm._create_chat_model` 的假模型注册表。

    默认每次调用返回一个新的 `FakeStructuredChatModel`；用例可通过 `use(model)`
    指定后续所有 `get_llm` 调用都返回同一个实例（如 Spy、故意失败的模型）。
    """

    def __init__(self) -> None:
        self._pinned: BaseChatModel | None = None
        self.calls: list[dict[str, Any]] = []

    def use(self, model: BaseChatModel | None) -> None:
        self._pinned = model

    def reset(self) -> None:
        self._pinned = None
        self.calls.clear()

    def create(self, **kwargs: Any) -> BaseChatModel:
        self.calls.append(dict(kwargs))
        if self._pinned is not None:
            return self._pinned
        return FakeStructuredChatModel()


fake_llm_registry = FakeLLMRegistry()
