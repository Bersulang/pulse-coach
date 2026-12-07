from collections import Counter
from typing import Any

from app.agent.state import PlanGenerationState
from app.schemas.fitness import ValidationIssue
from app.tools.catalog import get_exercise_map
from app.tools.filtering import compute_diet_totals

MAX_VALIDATION_RETRIES = 3
_CALORIE_TOLERANCE_PCT = 0.05
_PROTEIN_MIN_RATIO = 0.90


def _validate_workout(state: PlanGenerationState) -> tuple[list[ValidationIssue], int]:
    """校验训练草案硬约束，并返回全周总有效组数供跨领域仲裁使用。"""
    issues: list[ValidationIssue] = []
    draft = state.workout_draft
    profile = state.user_profile
    policy = state.goal_policy
    assert profile is not None and policy is not None

    if draft is None or not draft.weekly_schedule:
        issues.append(
            ValidationIssue(
                target="workout",
                code="MISSING_WORKOUT_DRAFT",
                message="未产出合法的周训练草案，请严格按 Schema 输出完整 weekly_schedule。",
            )
        )
        return issues, 0

    expected_days = profile.days_per_week or 3
    if len(draft.weekly_schedule) != expected_days:
        issues.append(
            ValidationIssue(
                target="workout",
                code="INVALID_TRAINING_DAYS",
                message=(
                    f"周训练天数应为 {expected_days} 天，当前为 {len(draft.weekly_schedule)} 天。"
                ),
            )
        )

    day_indices = [d.day_index for d in draft.weekly_schedule]
    if len(set(day_indices)) != len(day_indices):
        issues.append(
            ValidationIssue(
                target="workout",
                code="DUPLICATE_DAY_INDEX",
                message="weekly_schedule 中存在重复的 day_index，请确保训练日互不冲突。",
            )
        )

    valid_exercise_ids = {e.exercise_id for e in state.available_exercises}
    valid_evidence_ids = {e.evidence_id for e in state.evidence_context}
    exercise_map = get_exercise_map()

    invalid_ex_ids: list[str] = []
    muscle_sets: Counter[str] = Counter()
    total_weekly_sets = 0

    for day in draft.weekly_schedule:
        if not day.exercises:
            issues.append(
                ValidationIssue(
                    target="workout",
                    code="EMPTY_DAILY_WORKOUT",
                    message=f"第 {day.day_index} 天缺少具体动作安排。",
                )
            )
            continue

        for ex in day.exercises:
            total_weekly_sets += ex.sets
            if ex.exercise_id not in valid_exercise_ids:
                invalid_ex_ids.append(ex.exercise_id)
                continue

            if ex.rest_seconds < policy.min_rest_seconds:
                issues.append(
                    ValidationIssue(
                        target="workout",
                        code="REST_BELOW_MIN",
                        message=(
                            f"动作 {ex.exercise_id} 组间休息 {ex.rest_seconds}s "
                            f"低于目标下限 {policy.min_rest_seconds}s。"
                        ),
                    )
                )

            if policy.goal == "hypertrophy" and ex.reps_min is not None and ex.reps_max is not None:
                if ex.reps_min < 6 or ex.reps_max > 15:
                    issues.append(
                        ValidationIssue(
                            target="workout",
                            code="HYPERTROPHY_REPS_OUT_OF_RANGE",
                            message=(
                                f"增肌目标下动作 {ex.exercise_id} 次数 {ex.reps_min}-{ex.reps_max} "
                                "偏离建议区间 6-15 次。"
                            ),
                        )
                    )

            rec = exercise_map.get(ex.exercise_id)
            if rec is not None:
                for muscle in rec.primary_muscles:
                    muscle_sets[muscle] += ex.sets

    if invalid_ex_ids:
        issues.append(
            ValidationIssue(
                target="workout",
                code="INVALID_EXERCISE_ID",
                message=f"包含白名单外动作 ID：{sorted(set(invalid_ex_ids))}，请仅从候选池选取。",
            )
        )

    max_sets_per_muscle = policy.weekly_sets_range[1]
    overloaded_muscles = [
        f"{m}({cnt}组)" for m, cnt in muscle_sets.items() if cnt > max_sets_per_muscle
    ]
    if overloaded_muscles:
        issues.append(
            ValidationIssue(
                target="workout",
                code="MUSCLE_VOLUME_EXCEEDED",
                message=(
                    f"单肌群周组数超过上限 {max_sets_per_muscle} 组："
                    f"{', '.join(overloaded_muscles)}，请适当减量。"
                ),
            )
        )

    fake_ev = [eid for eid in draft.evidence_ids if eid not in valid_evidence_ids]
    if fake_ev:
        issues.append(
            ValidationIssue(
                target="workout",
                code="INVALID_EVIDENCE_ID",
                message=f"训练方案引用了不存在的循证 ID：{fake_ev}。",
            )
        )

    return issues, total_weekly_sets


def _validate_diet(state: PlanGenerationState) -> tuple[list[ValidationIssue], float]:
    """校验饮食草案硬约束（0% 过敏原泄露 + 代码精算热量/蛋白达标），返回实际总热量。"""
    issues: list[ValidationIssue] = []
    draft = state.diet_draft
    policy = state.goal_policy
    tdee_target = state.tdee_target
    macro_targets = state.macro_targets
    assert policy is not None and tdee_target is not None and macro_targets is not None

    if draft is None or not draft.meals:
        issues.append(
            ValidationIssue(
                target="diet",
                code="MISSING_DIET_DRAFT",
                message="未产出合法的每日饮食草案，请严格按 Schema 输出完整餐次。",
            )
        )
        return issues, 0.0

    valid_food_ids = {f.food_id for f in state.available_foods}
    valid_evidence_ids = {e.evidence_id for e in state.evidence_context}

    disallowed_foods = sorted(
        {
            item.food_id
            for meal in draft.meals
            for item in meal.foods
            if item.food_id not in valid_food_ids
        }
    )
    if disallowed_foods:
        issues.append(
            ValidationIssue(
                target="diet",
                code="INVALID_OR_ALLERGEN_FOOD_ID",
                message=(
                    f"包含白名单外或触发忌口/过敏原的食材 ID：{disallowed_foods}，"
                    "请仅从 available_foods 中选取。"
                ),
            )
        )

    computed_plan, unknown_ids = compute_diet_totals(draft, target_calories=tdee_target)
    if unknown_ids:
        issues.append(
            ValidationIssue(
                target="diet",
                code="UNKNOWN_FOOD_ID",
                message=f"食材库中不存在以下 food_id：{sorted(set(unknown_ids))}。",
            )
        )

    actual_kcal = computed_plan.actual_calories
    min_kcal = tdee_target * (1.0 - _CALORIE_TOLERANCE_PCT)
    max_kcal = tdee_target * (1.0 + _CALORIE_TOLERANCE_PCT)

    if not (min_kcal <= actual_kcal <= max_kcal):
        issues.append(
            ValidationIssue(
                target="diet",
                code="CALORIE_OUT_OF_RANGE",
                message=(
                    f"按克重代码精算的每日总热量为 {actual_kcal:.0f} kcal，"
                    f"偏离目标 {tdee_target:.0f} kcal ±5%"
                    f"（允许区间 {min_kcal:.0f}~{max_kcal:.0f}），请调整主食或蛋白克重。"
                ),
            )
        )

    if policy.calorie_floor == "bmr" and state.bmr is not None and actual_kcal < state.bmr * 0.98:
        issues.append(
            ValidationIssue(
                target="diet",
                code="BELOW_BMR_FLOOR",
                message=(
                    f"实际总热量 {actual_kcal:.0f} kcal 跌破基础代谢红线 {state.bmr:.0f} kcal，"
                    "请增加优质碳水或蛋白质克重。"
                ),
            )
        )

    min_protein = macro_targets.protein_g * _PROTEIN_MIN_RATIO
    if computed_plan.protein_g < min_protein:
        issues.append(
            ValidationIssue(
                target="diet",
                code="PROTEIN_BELOW_TARGET",
                message=(
                    f"按克重精算的每日蛋白质为 {computed_plan.protein_g:.1f}g，"
                    f"低于目标下限 {min_protein:.1f}g（目标 {macro_targets.protein_g:.1f}g）。"
                ),
            )
        )

    fake_ev = [eid for eid in draft.evidence_ids if eid not in valid_evidence_ids]
    if fake_ev:
        issues.append(
            ValidationIssue(
                target="diet",
                code="INVALID_EVIDENCE_ID",
                message=f"饮食方案引用了不存在的循证 ID：{fake_ev}。",
            )
        )

    return issues, actual_kcal


def head_coach_validator_node(state: PlanGenerationState) -> dict[str, Any]:
    """主教练校验与跨领域仲裁节点（0 Token，全量覆写 validation_errors）。"""
    workout_issues, total_weekly_sets = _validate_workout(state)
    diet_issues, actual_kcal = _validate_diet(state)
    issues = [*workout_issues, *diet_issues]

    # 跨领域冲突仲裁：热量缺口期叠加过高训练容量 → 过度训练过载预警
    profile = state.user_profile
    policy = state.goal_policy
    if (
        profile is not None
        and policy is not None
        and policy.calorie_delta_pct <= -0.15
        and profile.days_per_week
    ):
        max_deficit_weekly_sets = profile.days_per_week * 20
        if total_weekly_sets > max_deficit_weekly_sets and actual_kcal > 0:
            issues.append(
                ValidationIssue(
                    target="workout",
                    code="CROSS_DOMAIN_OVERLOAD",
                    message=(
                        f"减脂/减重缺口期周总组数达 {total_weekly_sets} 组，"
                        f"超过安全上限 {max_deficit_weekly_sets} 组，"
                        "存在恢复不足与过度训练风险，请适当削减训练容量。"
                    ),
                )
            )

    if issues:
        return {
            "validation_errors": issues,
            "retry_count": state.retry_count + 1,
        }
    return {"validation_errors": []}
