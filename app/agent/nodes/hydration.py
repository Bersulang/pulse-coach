from typing import Any

from langchain_core.messages import AIMessage

from app.agent.state import PlanGenerationState
from app.schemas.fitness import (
    DailyWorkout,
    DailyWorkoutDraft,
    DietPlanDraft,
    EvidenceCitation,
    ExerciseCandidate,
    ExerciseDraft,
    ExerciseItem,
    FoodCandidate,
    MealDraft,
    MealFoodDraft,
    WorkoutPlan,
    WorkoutPlanDraft,
)
from app.tools.catalog import get_evidence_map, get_exercise_map
from app.tools.filtering import compute_diet_totals

_FALLBACK_COACH_NOTE = "保持动作全程可控，优先保证动作质量与关节无痛。"


def _fallback_exercise_draft(
    cand: ExerciseCandidate,
    *,
    sets: int,
    reps_min: int,
    reps_max: int,
    rest: int,
) -> ExerciseDraft:
    """兜底模板单动作：计时型动作按建议时长填写，次数型动作按目标次数区间填写。"""
    if cand.measure == "timed":
        return ExerciseDraft(
            exercise_id=cand.exercise_id,
            sets=sets,
            duration_seconds=cand.suggested_duration_seconds or 30,
            rest_seconds=rest,
            coach_note=_FALLBACK_COACH_NOTE,
        )
    return ExerciseDraft(
        exercise_id=cand.exercise_id,
        sets=sets,
        reps_min=reps_min,
        reps_max=reps_max,
        rest_seconds=rest,
        coach_note=_FALLBACK_COACH_NOTE,
    )


def _build_fallback_workout(state: PlanGenerationState) -> WorkoutPlanDraft:
    """基于安全动作池构建确定性保守训练模板（零违规）。"""
    profile = state.user_profile
    policy = state.goal_policy
    assert profile is not None and policy is not None

    days = profile.days_per_week or 3
    pool = state.available_exercises
    rest = max(policy.min_rest_seconds, 60)

    if policy.goal == "strength":
        reps_min, reps_max, sets = 3, 5, 3
    elif policy.goal == "hypertrophy":
        reps_min, reps_max, sets = 8, 12, 3
    else:
        reps_min, reps_max, sets = 10, 12, 3

    # 将训练日均匀分布在 1~7 天内
    step = max(1, 7 // days)
    day_indices = [min(7, 1 + i * step) for i in range(days)]
    # 防止尾部碰撞导致重复 day_index
    unique_days: list[int] = []
    for d in day_indices:
        while d in unique_days and d < 7:
            d += 1
        if d not in unique_days:
            unique_days.append(d)
    while len(unique_days) < days:
        for cand in range(1, 8):
            if cand not in unique_days:
                unique_days.append(cand)
                break
    unique_days.sort()

    exercise_map = get_exercise_map()
    max_muscle_sets = policy.weekly_sets_range[1]
    muscle_sets: dict[str, int] = {}
    exercises_per_day = min(4, len(pool))
    schedule: list[DailyWorkoutDraft] = []
    for i, day_idx in enumerate(unique_days):
        drafts: list[ExerciseDraft] = []
        used_today: set[str] = set()
        for offset in range(len(pool)):
            if len(drafts) >= exercises_per_day:
                break
            cand = pool[(i * 2 + offset) % len(pool)]
            if cand.exercise_id in used_today:
                continue
            rec = exercise_map.get(cand.exercise_id)
            primaries = rec.primary_muscles if rec is not None else ()
            if any(muscle_sets.get(m, 0) + sets > max_muscle_sets for m in primaries):
                continue
            used_today.add(cand.exercise_id)
            for m in primaries:
                muscle_sets[m] = muscle_sets.get(m, 0) + sets
            drafts.append(
                _fallback_exercise_draft(
                    cand, sets=sets, reps_min=reps_min, reps_max=reps_max, rest=rest
                )
            )
        if not drafts:
            # 极端窄池下至少保留 1 个最保守动作（2 组）
            cand = pool[i % len(pool)]
            drafts.append(
                _fallback_exercise_draft(
                    cand, sets=2, reps_min=reps_min, reps_max=reps_max, rest=rest
                )
            )
        schedule.append(
            DailyWorkoutDraft(
                day_index=day_idx,
                focus="全身基础适应性训练（保守安全模板）",
                exercises=drafts,
            )
        )

    ev_ids = [e.evidence_id for e in state.evidence_context[:2]]
    return WorkoutPlanDraft(
        summary="系统已启用保守安全兜底训练模板，严格遵守你的器材、伤病与恢复安全边界。",
        weekly_schedule=schedule,
        evidence_ids=ev_ids,
    )


def _pick_food(
    foods: list[FoodCandidate], category: str, *, high_protein: bool = False
) -> FoodCandidate | None:
    matched = [f for f in foods if f.category == category]
    if not matched:
        return None
    if high_protein:
        matched.sort(key=lambda f: (-f.protein_per_100g, f.food_id))
    return matched[0]


def _build_fallback_diet(state: PlanGenerationState) -> DietPlanDraft:
    """基于过敏原过滤后的安全食材池，用纯代数求解精确达标的三餐保守饮食模板。"""
    tdee_target = state.tdee_target or 1800.0
    macro_targets = state.macro_targets
    foods = state.available_foods
    if not foods:
        return DietPlanDraft(meals=[], evidence_ids=[])

    protein_food = _pick_food(foods, "protein", high_protein=True) or foods[0]
    carb_food = _pick_food(foods, "carbs") or foods[0]
    veg_food = _pick_food(foods, "vegetable")
    fat_food = _pick_food(foods, "fat")

    used_kcal = 0.0
    veg_grams = 300.0 if veg_food is not None else 0.0
    if veg_food is not None:
        used_kcal += veg_food.kcal_per_100g * (veg_grams / 100.0)

    target_protein = macro_targets.protein_g if macro_targets is not None else 100.0
    if protein_food.protein_per_100g > 0:
        # 预留约 15% 蛋白质由主食与蔬菜贡献，其余由核心蛋白食材提供
        protein_grams = round(
            min(650.0, max(120.0, (target_protein * 0.85) / protein_food.protein_per_100g * 100.0)),
            0,
        )
    else:
        protein_grams = 200.0
    used_kcal += protein_food.kcal_per_100g * (protein_grams / 100.0)

    # 预留约 20% 热量给优质脂肪（如有），其余精确分配给主食碳水
    fat_grams = 0.0
    if fat_food is not None and fat_food.kcal_per_100g > 0 and tdee_target - used_kcal > 150:
        fat_kcal = min(tdee_target * 0.22, (tdee_target - used_kcal) * 0.35)
        fat_grams = round(min(90.0, max(5.0, fat_kcal / fat_food.kcal_per_100g * 100.0)), 0)
        used_kcal += fat_food.kcal_per_100g * (fat_grams / 100.0)

    remaining_kcal = max(0.0, tdee_target - used_kcal)
    carb_grams = (
        round(min(1500.0, max(50.0, remaining_kcal / carb_food.kcal_per_100g * 100.0)), 0)
        if carb_food.kcal_per_100g > 0
        else 200.0
    )

    # 按 25% / 40% / 35% 分配至早、午、晚餐
    splits = (("breakfast", 0.25), ("lunch", 0.40), ("dinner", 0.35))
    meals: list[MealDraft] = []
    for meal_type, ratio in splits:
        items: list[MealFoodDraft] = [
            MealFoodDraft(
                food_id=protein_food.food_id,
                grams=round(protein_grams * ratio, 1),
                prep_note="少油清烹",
            ),
            MealFoodDraft(
                food_id=carb_food.food_id,
                grams=round(carb_grams * ratio, 1),
                prep_note="标准熟重/干重计量",
            ),
        ]
        if veg_food is not None and meal_type in ("lunch", "dinner"):
            items.append(
                MealFoodDraft(
                    food_id=veg_food.food_id,
                    grams=round(veg_grams * 0.5, 1),
                    prep_note="白灼或清炒",
                )
            )
        if fat_food is not None and fat_grams >= 10 and meal_type == "lunch":
            items.append(
                MealFoodDraft(
                    food_id=fat_food.food_id,
                    grams=fat_grams,
                    prep_note="凉拌或佐餐",
                )
            )
        meals.append(MealDraft(meal_type=meal_type, foods=items))

    ev_ids = [e.evidence_id for e in state.evidence_context[:2]]
    return DietPlanDraft(meals=meals, evidence_ids=ev_ids)


def safe_fallback_node(state: PlanGenerationState) -> dict[str, Any]:
    """重试耗尽终态兜底节点（0 Token）：纯代码装配零违规、过敏原安全的保守方案。"""
    return {
        "workout_draft": _build_fallback_workout(state),
        "diet_draft": _build_fallback_diet(state),
        "validation_errors": [],
        "is_fallback": True,
    }


def _build_citations(evidence_ids: list[str]) -> list[EvidenceCitation]:
    evidence_map = get_evidence_map()
    citations: list[EvidenceCitation] = []
    seen: set[str] = set()
    for eid in evidence_ids:
        if eid in seen:
            continue
        rec = evidence_map.get(eid)
        if rec is not None:
            seen.add(eid)
            citations.append(
                EvidenceCitation(
                    evidence_id=rec.evidence_id,
                    citation=rec.citation,
                    doi=rec.doi,
                    conclusion=rec.conclusion,
                )
            )
    return citations


def hydration_node(state: PlanGenerationState) -> dict[str, Any]:
    """三锚定确定性回填节点（0 Token）：Draft DTO → 完整 Domain DTO。"""
    if state.workout_draft is None or state.diet_draft is None or state.tdee_target is None:
        raise ValueError("HydrationNode 执行前 workout_draft、diet_draft、tdee_target 不能为空")

    exercise_map = get_exercise_map()
    hydrated_days: list[DailyWorkout] = []
    for day in state.workout_draft.weekly_schedule:
        items: list[ExerciseItem] = []
        for ex in day.exercises:
            rec = exercise_map[ex.exercise_id]
            items.append(
                ExerciseItem(
                    **ex.model_dump(),
                    name=rec.name,
                    required_equipment=list(rec.required_equipment),
                    demo_images=list(rec.demo_images),
                    target_muscles=list(rec.primary_muscles),
                )
            )
        hydrated_days.append(
            DailyWorkout(
                day_index=day.day_index,
                focus=day.focus,
                exercises=items,
                status="pending",
                rpe_score=None,
            )
        )

    workout_plan = WorkoutPlan(
        summary=state.workout_draft.summary,
        weekly_schedule=hydrated_days,
        evidence_ids=list(state.workout_draft.evidence_ids),
        citations=_build_citations(state.workout_draft.evidence_ids),
    )

    diet_plan, unknown_foods = compute_diet_totals(
        state.diet_draft,
        target_calories=state.tdee_target,
        citations=_build_citations(state.diet_draft.evidence_ids),
    )
    if unknown_foods:
        raise ValueError(f"HydrationNode 遇到未通过校验的非法 food_id: {unknown_foods}")

    prefix = "【保守安全兜底方案】" if state.is_fallback else "【个性化方案已生成】"
    summary_msg = (
        f"{prefix}已为你生成每周 {len(workout_plan.weekly_schedule)} 天的训练计划，"
        f"以及每日 {diet_plan.actual_calories:.0f} kcal"
        f"（蛋白质 {diet_plan.protein_g:.0f}g）的饮食方案。"
        "请核对详情，确认无误后将正式写入你的日程。"
    )
    return {
        "workout_plan": workout_plan,
        "diet_plan": diet_plan,
        "messages": [AIMessage(content=summary_msg)],
    }
