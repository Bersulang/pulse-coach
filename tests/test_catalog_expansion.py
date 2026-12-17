"""回归：扩充后的食物库与动作库的数据质量、规划候选池边界与识图用油规则。"""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.agent.nodes.hydration import _fallback_exercise_draft
from app.schemas.diet import DetectedFoodDraft
from app.schemas.fitness import ExerciseCandidate, GoalPolicy, MuscleGroup, UserProfile
from app.tools.catalog import (
    PLANNING_FOOD_CATEGORIES,
    ExerciseRecord,
    load_exercises,
    load_foods,
)
from app.tools.diet_vision import _build_food_catalog_menu, build_plated_meal_preview
from app.tools.filtering import filter_exercises, filter_foods

# 含酒精饮品的热量包含酒精（7 kcal/g），不能用三大营养素反推
_ALCOHOL_FOOD_IDS = {"drink_beer"}


# =============================================================================
# 食物库
# =============================================================================


def test_food_catalog_size_and_categories() -> None:
    foods = load_foods()
    assert len(foods) >= 150
    categories = {f.category for f in foods}
    assert PLANNING_FOOD_CATEGORIES <= categories
    assert {"dish", "snack", "beverage"} <= categories


def test_food_macros_consistent_with_calories() -> None:
    """热量需与 4/4/9 系数推算值大致吻合（膳食纤维等造成的偏差在容差内）。"""
    for food in load_foods():
        if food.food_id in _ALCOHOL_FOOD_IDS:
            continue
        derived = 4 * food.protein_per_100g + 4 * food.carbs_per_100g + 9 * food.fat_per_100g
        tolerance = 0.15 * food.kcal_per_100g + 15
        assert abs(food.kcal_per_100g - derived) <= tolerance, (
            f"{food.food_id}: 标注 {food.kcal_per_100g} kcal，宏量推算 {derived:.0f} kcal"
        )


def test_food_names_and_aliases_are_unique() -> None:
    seen: dict[str, str] = {}
    for food in load_foods():
        for label in (food.name, *food.aliases):
            assert label.strip() == label and label, f"{food.food_id} 存在空白名称或别名"
            assert label not in seen, f"「{label}」同时指向 {seen.get(label)} 与 {food.food_id}"
            seen[label] = food.food_id


def test_planning_pool_excludes_dishes_snacks_and_beverages() -> None:
    profile = UserProfile(cooking_condition="eat_out", dietary_restrictions=[])
    pool = filter_foods(profile)
    assert pool
    assert {c.category for c in pool} <= PLANNING_FOOD_CATEGORIES
    assert all(not c.food_id.startswith(("dish_", "snack_", "drink_")) for c in pool)


def test_planning_pool_still_respects_allergens() -> None:
    profile = UserProfile(
        cooking_condition="self_cook",
        dietary_restrictions=["peanut_allergy", "seafood_allergy", "vegan"],
    )
    food_map = {f.food_id: f for f in load_foods()}
    for cand in filter_foods(profile):
        excluded = set(food_map[cand.food_id].excluded_for)
        assert excluded.isdisjoint({"peanut_allergy", "seafood_allergy", "vegan"})


def test_catalog_menu_lists_aliases_for_recognition() -> None:
    menu = _build_food_catalog_menu()
    assert "- dish_tomato_egg: 番茄炒蛋（又名：西红柿炒鸡蛋、西红柿炒蛋）" in menu
    assert "dish_kung_pao_chicken: 宫保鸡丁" in menu


def test_dish_with_oil_included_skips_hidden_cooking_oil() -> None:
    preview = build_plated_meal_preview(
        [
            DetectedFoodDraft(
                food_id="dish_kung_pao_chicken", estimated_grams=200, cooking_method="stir_fried"
            ),
            DetectedFoodDraft(
                food_id="steamed_white_rice", estimated_grams=150, cooking_method="steamed_boiled"
            ),
        ],
        "lunch",
    )
    assert not any(item.is_cooking_oil for item in preview.items)
    assert preview.total_calories == pytest.approx(200 * 2.0 + 130 * 1.5, abs=0.2)


def test_plain_ingredient_still_gets_hidden_cooking_oil() -> None:
    preview = build_plated_meal_preview(
        [
            DetectedFoodDraft(
                food_id="dish_kung_pao_chicken", estimated_grams=200, cooking_method="stir_fried"
            ),
            DetectedFoodDraft(food_id="bok_choy", estimated_grams=150, cooking_method="stir_fried"),
        ],
        "dinner",
    )
    oil_items = [item for item in preview.items if item.is_cooking_oil]
    assert len(oil_items) == 1
    assert oil_items[0].grams == 8.0
    assert "滑块" not in oil_items[0].name


def test_unmatched_dish_warning_no_longer_mentions_slider() -> None:
    preview = build_plated_meal_preview(
        [DetectedFoodDraft(unmatched_name="神秘炖菜", estimated_grams=200)],
        "dinner",
    )
    assert preview.warnings
    assert all("滑块" not in w for w in preview.warnings)


# =============================================================================
# 动作库
# =============================================================================


def test_exercise_catalog_size_and_muscle_coverage() -> None:
    exercises = load_exercises()
    assert len(exercises) >= 80
    for muscle in get_args(MuscleGroup):
        count = sum(1 for ex in exercises if muscle in ex.primary_muscles)
        assert count >= 3, f"肌群 {muscle} 作为主要肌群的动作不足 3 个"


def test_high_impact_exercises_are_contraindicated_for_knee_and_ankle() -> None:
    for ex in load_exercises():
        if ex.impact_level == "high":
            assert {"knee_pain", "ankle_instability"} <= set(ex.contraindicated_injuries), (
                ex.exercise_id
            )


def test_timed_exercises_carry_suggested_duration() -> None:
    timed = {ex.exercise_id: ex for ex in load_exercises() if ex.measure == "timed"}
    assert {"plank", "wall_sit", "brisk_incline_walk", "side_plank"} <= set(timed)
    assert all(ex.suggested_duration_seconds for ex in timed.values())


def test_exercise_record_rejects_measure_mismatch() -> None:
    base = {
        "exercise_id": "probe",
        "name": "探针动作",
        "required_equipment": ["bodyweight"],
        "impact_level": "low",
        "primary_muscles": ["core"],
    }
    with pytest.raises(ValidationError):
        ExerciseRecord.model_validate({**base, "measure": "timed"})
    with pytest.raises(ValidationError):
        ExerciseRecord.model_validate({**base, "suggested_duration_seconds": 30})


def test_filtered_candidates_expose_measure_to_planner() -> None:
    profile = UserProfile(equipment=["bodyweight", "cardio_machine"], injuries=[])
    policy = GoalPolicy(goal="fat_loss", calorie_delta_pct=-0.15, protein_g_per_kg=1.6)
    result = filter_exercises(profile, policy)
    by_id = {c.exercise_id: c for c in result.candidates}
    assert by_id["plank"].measure == "timed"
    assert by_id["plank"].suggested_duration_seconds == 30
    assert by_id["push_up"].measure == "reps"
    assert "stationary_bike" in by_id


def test_bodyweight_only_pool_is_rich_enough() -> None:
    profile = UserProfile(equipment=["bodyweight"], injuries=["knee_pain"])
    policy = GoalPolicy(
        goal="fat_loss", calorie_delta_pct=-0.15, protein_g_per_kg=1.6, require_low_impact=True
    )
    result = filter_exercises(profile, policy)
    assert not result.warnings
    assert len(result.candidates) >= 15


def test_fallback_draft_uses_duration_for_timed_exercise() -> None:
    timed = ExerciseCandidate(
        exercise_id="plank", name="平板支撑", measure="timed", suggested_duration_seconds=30
    )
    draft = _fallback_exercise_draft(timed, sets=3, reps_min=10, reps_max=12, rest=60)
    assert draft.duration_seconds == 30
    assert draft.reps_min is None and draft.reps_max is None

    reps = ExerciseCandidate(exercise_id="push_up", name="标准俯卧撑")
    draft = _fallback_exercise_draft(reps, sets=3, reps_min=10, reps_max=12, rest=60)
    assert (draft.reps_min, draft.reps_max, draft.duration_seconds) == (10, 12, None)
