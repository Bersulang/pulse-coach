from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from app.schemas.fitness import (
    DietPlan,
    DietPlanDraft,
    EvidenceCitation,
    EvidenceItem,
    ExerciseCandidate,
    FoodCandidate,
    GoalPolicy,
    MealFoodItem,
    MealItem,
    UserProfile,
)
from app.tools.catalog import (
    PLANNING_FOOD_CATEGORIES,
    ExerciseRecord,
    get_food_map,
    load_evidence,
    load_exercises,
    load_foods,
)

_MIN_EXERCISE_POOL_SIZE = 6


class ExerciseFilterResult(BaseModel):
    """动作库硬过滤与降级补充结果（只读）。"""

    model_config = ConfigDict(frozen=True)

    candidates: tuple[ExerciseCandidate, ...]
    warnings: tuple[str, ...] = ()
    is_empty: bool = False


def _to_exercise_candidate(rec: ExerciseRecord) -> ExerciseCandidate:
    return ExerciseCandidate(
        exercise_id=rec.exercise_id,
        name=rec.name,
        primary_muscles=list(rec.primary_muscles),
        measure=rec.measure,
        suggested_duration_seconds=rec.suggested_duration_seconds,
    )


def filter_exercises(profile: UserProfile, policy: GoalPolicy) -> ExerciseFilterResult:
    """确定性动作硬过滤（器材 ∩ 伤病 ∩ 冲击等级），不足 6 个时补充安全徒手低冲击动作。"""
    user_equipment = set(profile.equipment or ("bodyweight",))
    user_injuries = set(profile.injuries or ())
    warnings: list[str] = []

    all_exercises = load_exercises()
    matched: list[ExerciseRecord] = [
        ex
        for ex in all_exercises
        if set(ex.required_equipment).issubset(user_equipment)
        and user_injuries.isdisjoint(ex.contraindicated_injuries)
        and not (policy.require_low_impact and ex.impact_level == "high")
    ]

    if len(matched) < _MIN_EXERCISE_POOL_SIZE:
        matched_ids = {ex.exercise_id for ex in matched}
        fallback_bodyweight = [
            ex
            for ex in all_exercises
            if ex.exercise_id not in matched_ids
            and ex.required_equipment == ("bodyweight",)
            and ex.impact_level == "low"
            and user_injuries.isdisjoint(ex.contraindicated_injuries)
        ]
        if fallback_bodyweight:
            matched.extend(fallback_bodyweight)
            warnings.append("受限于当前器材与伤病组合，已自动补充安全徒手低冲击替代动作。")

    if not matched:
        warnings.append("多部位伤病叠加导致无安全可用动作，超出 AI 自动编排范围。")
        return ExerciseFilterResult(candidates=(), warnings=tuple(warnings), is_empty=True)

    # 力量与增肌目标优先将多关节复合动作排在前面，提升上下文信噪比
    if policy.goal in ("strength", "hypertrophy"):
        matched.sort(key=lambda ex: (not ex.is_compound, ex.exercise_id))

    return ExerciseFilterResult(
        candidates=tuple(_to_exercise_candidate(ex) for ex in matched),
        warnings=tuple(warnings),
        is_empty=False,
    )


def filter_foods(profile: UserProfile) -> tuple[FoodCandidate, ...]:
    """确定性食物硬过滤：仅保留基础食材类别，严格剔除过敏原/忌口并匹配烹饪条件。"""
    user_restrictions = set(profile.dietary_restrictions or ())
    candidates: list[FoodCandidate] = []

    for food in load_foods():
        if food.category not in PLANNING_FOOD_CATEGORIES:
            continue
        if not user_restrictions.isdisjoint(food.excluded_for):
            continue
        if profile.cooking_condition not in food.suitable_cooking:
            continue
        candidates.append(
            FoodCandidate(
                food_id=food.food_id,
                name=food.name,
                category=food.category,
                kcal_per_100g=food.kcal_per_100g,
                protein_per_100g=food.protein_per_100g,
                carbs_per_100g=food.carbs_per_100g,
                fat_per_100g=food.fat_per_100g,
            )
        )
    return tuple(candidates)


def retrieve_evidence(
    profile: UserProfile,
    policy: GoalPolicy,
    query_terms: Sequence[str] = (),
    top_k: int = 5,
) -> tuple[EvidenceItem, ...]:
    """0-Embedding 内存结构化循证检索（目标/水平硬过滤 + 确定性关键词打分）。"""
    terms = {
        policy.goal.lower(),
        profile.training_level.lower(),
        *(t.strip().lower() for t in query_terms if t.strip()),
    }
    if policy.require_low_impact:
        terms.add("weight_loss")

    scored: list[tuple[int, str, EvidenceItem]] = []
    for item in load_evidence():
        if policy.goal not in item.applicable_goals:
            continue
        if profile.training_level not in item.population:
            continue

        item_keywords = {kw.lower() for kw in item.keywords}
        overlap = len(terms & item_keywords)
        # 优先匹配目标覆盖更聚焦的文献
        specificity_bonus = 2 if len(item.applicable_goals) <= 2 else 0
        scored.append((overlap + specificity_bonus, item.evidence_id, item))

    scored.sort(key=lambda row: (-row[0], row[1]))
    return tuple(row[2] for row in scored[:top_k])


def compute_diet_totals(
    diet_draft: DietPlanDraft,
    target_calories: float,
    citations: list[EvidenceCitation] | None = None,
) -> tuple[DietPlan, list[str]]:
    """按 data/foods.json 纯代码精算每餐与全天热量及三大宏量（杜绝 LLM 口算幻觉）。

    返回：(计算后的 DietPlan, 未命中的非法 food_id 列表)。
    """
    food_map = get_food_map()
    unknown_food_ids: list[str] = []
    meals: list[MealItem] = []

    total_kcal = 0.0
    total_pro = 0.0
    total_carbs = 0.0
    total_fat = 0.0

    for meal_draft in diet_draft.meals:
        meal_foods: list[MealFoodItem] = []
        m_kcal = m_pro = m_carbs = m_fat = 0.0

        for item in meal_draft.foods:
            record = food_map.get(item.food_id)
            if record is None:
                unknown_food_ids.append(item.food_id)
                continue

            ratio = item.grams / 100.0
            kcal = round(record.kcal_per_100g * ratio, 1)
            pro = round(record.protein_per_100g * ratio, 1)
            carbs = round(record.carbs_per_100g * ratio, 1)
            fat = round(record.fat_per_100g * ratio, 1)

            meal_foods.append(
                MealFoodItem(
                    food_id=item.food_id,
                    grams=item.grams,
                    prep_note=item.prep_note,
                    name=record.name,
                    calories=kcal,
                    protein_g=pro,
                    carbs_g=carbs,
                    fat_g=fat,
                )
            )
            m_kcal += kcal
            m_pro += pro
            m_carbs += carbs
            m_fat += fat

        meals.append(
            MealItem(
                meal_type=meal_draft.meal_type,
                foods=meal_foods,
                calories=round(m_kcal, 1),
                protein_g=round(m_pro, 1),
                carbs_g=round(m_carbs, 1),
                fat_g=round(m_fat, 1),
            )
        )
        total_kcal += m_kcal
        total_pro += m_pro
        total_carbs += m_carbs
        total_fat += m_fat

    plan = DietPlan(
        target_calories=round(target_calories, 1),
        actual_calories=round(total_kcal, 1),
        protein_g=round(total_pro, 1),
        carbs_g=round(total_carbs, 1),
        fat_g=round(total_fat, 1),
        meals=meals,
        evidence_ids=list(diet_draft.evidence_ids),
        citations=citations or [],
    )
    return plan, unknown_food_ids
