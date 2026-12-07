import json
from collections.abc import Callable
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel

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
        return content if isinstance(content, str) else str(content)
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

    return WorkoutPlanDraft(
        summary="沙盒确定性生成的周训练草案，严格锚定安全动作池与目标策略。",
        weekly_schedule=schedule,
        evidence_ids=ev_ids,
    )


def _build_mock_diet_draft(payload: dict[str, Any]) -> DietPlanDraft:
    foods: list[dict[str, Any]] = payload.get("available_foods", [])
    evidence: list[dict[str, Any]] = payload.get("evidence_context", [])
    tdee_target = float(payload.get("tdee_target") or 1800.0)
    macro_targets: dict[str, Any] = payload.get("macro_targets", {})
    target_protein = float(macro_targets.get("protein_g") or 120.0)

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
                food_id=pro_food["food_id"], grams=round(pro_g * ratio, 1), prep_note="清烹"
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


class FakeStructuredChatModel(BaseChatModel):
    """官网沙盒与零成本评测专用的确定性 Mock 模型切面（对应 ADR-11）。

    默认开启 simulate_retry=True：首轮训练草案故意触发一次轻度休息秒数违规，
    真实跑通 HeadCoachValidator 拦截 → Send() 定向单边重跑 → 二轮自愈全过程。
    """

    simulate_retry: bool = True
    always_fail_workout: bool = False

    @property
    def _llm_type(self) -> str:
        return "pulse-coach-fake-structured"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="mock-ok"))])

    def with_structured_output(
        self,
        schema: dict[str, Any] | type[BaseModel],
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        def _invoke(messages: Any) -> BaseModel:
            raw = _extract_last_content(messages)
            if isinstance(schema, type) and schema.__name__ == "UserProfilePatch":
                return schema.model_validate(_build_mock_profile_patch(raw))
            payload = json.loads(raw)
            if schema is WorkoutPlanDraft:
                return _build_mock_workout_draft(
                    payload,
                    simulate_retry=self.simulate_retry,
                    always_fail=self.always_fail_workout,
                )
            if schema is DietPlanDraft:
                return _build_mock_diet_draft(payload)
            raise ValueError(f"FakeStructuredChatModel 暂不支持目标 Schema: {schema}")

        fn: Callable[[Any], BaseModel] = _invoke
        return RunnableLambda(fn)
