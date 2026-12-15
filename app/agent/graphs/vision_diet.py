import json
from datetime import date
from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.agent.nodes import get_node_llm
from app.schemas.diet import (
    BudgetStatus,
    DailyBudgetSummary,
    RebalanceMealDraft,
    RebalanceSuggestion,
)
from app.schemas.fitness import (
    DietPlan,
    DietPlanDraft,
    FoodCandidate,
    MealDraft,
    MealFoodDraft,
    MealItem,
    MealType,
    UserProfile,
)
from app.tools.filtering import compute_diet_totals, filter_foods

if TYPE_CHECKING:
    from app.core.models import ActivePlan, DietLog

OVERAGE_TRIGGER_KCAL = 150.0
MIN_SAFE_REMAINING_MEAL_KCAL = 300.0
_MEAL_SHARE: dict[MealType, float] = {
    "breakfast": 0.25,
    "lunch": 0.35,
    "dinner": 0.30,
    "snack": 0.10,
}

_GENTLE_RECOVERY_MESSAGE = (
    "今天放松享用即可，切勿通过断食或次日极端节食补偿；"
    "明天恢复正常饮食节律，并顺手增加 2000~3000 步轻松步行即可。"
)

_REBALANCE_SYSTEM_PROMPT = """你是 Pulse-Coach 运动营养师（RebalanceDietitianAgent）。
用户本餐热量偏高，请仅基于给定【剩余热量预算】【剩余蛋白质缺口】【剩余餐次列表】
与【过敏原安全食材白名单】重新分配今日剩余餐次：
1. 只能从 available_foods 中选择 food_id 并填写合理克重 grams，严禁自造 ID 或使用白名单外食材。
2. 仅输出 remaining_meal_types 中的餐次，严禁输出空餐次。
3. 严禁自行口算总热量，后端将按 food_id 与 grams 纯代码精算，
   请确保汇总热量不超过 remaining_calories（容差 ≤ +5%）。
4. 优先选择高蛋白、低脂肪食材保住蛋白质目标，并搭配适量低热量蔬菜提升饱腹感。"""


def evaluate_daily_budget(
    *,
    local_date: date,
    timezone_name: str,
    daily_logs: list["DietLog"],
    active_plan: "ActivePlan | None",
    latest_meal_type: MealType | None = None,
    latest_meal_calories: float = 0.0,
) -> tuple[DailyBudgetSummary, list[MealType]]:
    """纯代码确定性汇总当日饮食摄入并判定是否触发动态预算再平衡。"""
    consumed_calories = round(sum(float(log.calories) for log in daily_logs), 1)
    consumed_protein_g = round(sum(float(log.protein_g) for log in daily_logs), 1)
    consumed_carbs_g = round(sum(float(log.carbs_g) for log in daily_logs), 1)
    consumed_fat_g = round(sum(float(log.fat_g) for log in daily_logs), 1)

    logged_meal_types: list[MealType] = []
    seen_meals: set[str] = set()
    for log in daily_logs:
        mt = cast(MealType, log.meal_type)
        if mt not in seen_meals:
            seen_meals.add(mt)
            logged_meal_types.append(mt)

    if active_plan is None:
        summary = DailyBudgetSummary(
            local_date=local_date,
            timezone=timezone_name,
            consumed_calories=consumed_calories,
            consumed_protein_g=consumed_protein_g,
            consumed_carbs_g=consumed_carbs_g,
            consumed_fat_g=consumed_fat_g,
            logged_meal_types=logged_meal_types,
            budget_status="no_plan",
        )
        return summary, []

    diet_plan = DietPlan.model_validate(active_plan.diet_plan)
    target_calories = diet_plan.target_calories
    target_protein_g = diet_plan.protein_g
    target_carbs_g = diet_plan.carbs_g
    target_fat_g = diet_plan.fat_g

    remaining_calories = round(target_calories - consumed_calories, 1)
    remaining_protein_g = round(target_protein_g - consumed_protein_g, 1)
    remaining_carbs_g = round(target_carbs_g - consumed_carbs_g, 1)
    remaining_fat_g = round(target_fat_g - consumed_fat_g, 1)

    logged_set = set(logged_meal_types)
    if latest_meal_type == "dinner":
        remaining_meals: list[MealType] = []
    elif latest_meal_type == "lunch":
        remaining_meals = ["dinner"] if "dinner" not in logged_set else []
    elif latest_meal_type == "breakfast":
        remaining_meals = [m for m in ("lunch", "dinner") if m not in logged_set]
    else:
        remaining_meals = [m for m in ("breakfast", "lunch", "dinner") if m not in logged_set]

    exceeded_today = remaining_calories < 0
    exceeded_single_meal = (latest_meal_type is not None) and (
        latest_meal_calories
        > target_calories * _MEAL_SHARE[latest_meal_type] + OVERAGE_TRIGGER_KCAL
    )

    budget_status: BudgetStatus
    if not (exceeded_today or exceeded_single_meal):
        budget_status = "on_track"
    elif not remaining_meals or remaining_calories < MIN_SAFE_REMAINING_MEAL_KCAL * len(
        remaining_meals
    ):
        budget_status = "exceeded_no_remaining_meals"
    else:
        budget_status = "exceeded"

    summary = DailyBudgetSummary(
        local_date=local_date,
        timezone=timezone_name,
        target_calories=target_calories,
        target_protein_g=target_protein_g,
        target_carbs_g=target_carbs_g,
        target_fat_g=target_fat_g,
        consumed_calories=consumed_calories,
        consumed_protein_g=consumed_protein_g,
        consumed_carbs_g=consumed_carbs_g,
        consumed_fat_g=consumed_fat_g,
        remaining_calories=remaining_calories,
        remaining_protein_g=remaining_protein_g,
        remaining_carbs_g=remaining_carbs_g,
        remaining_fat_g=remaining_fat_g,
        logged_meal_types=logged_meal_types,
        budget_status=budget_status,
    )
    return summary, remaining_meals


class DietRebalanceState(BaseModel):
    """链路二动态预算再平衡编排子图状态。"""

    user_profile: UserProfile | None = None
    budget: DailyBudgetSummary
    remaining_meal_types: list[MealType] = Field(default_factory=list)
    available_foods: list[FoodCandidate] = Field(default_factory=list)
    rebalance: RebalanceSuggestion | None = None


def budget_gate(state: DietRebalanceState) -> dict[str, Any]:
    """零 Token 确定性门控节点：未超标直出、无余餐/过低转温和恢复、其余筛选安全食材池。"""
    status = state.budget.budget_status
    if status in ("no_plan", "on_track"):
        return {
            "rebalance": RebalanceSuggestion(
                action="none",
                message="今日饮食预算控制良好，按原计划继续执行即可。",
            )
        }
    if status == "exceeded_no_remaining_meals":
        return {}

    foods = filter_foods(state.user_profile or UserProfile())
    return {"available_foods": list(foods)}


def gentle_recovery(_state: DietRebalanceState) -> dict[str, Any]:
    """零 Token 反进食障碍（Anti-ED）温和恢复节点：拒绝极端断食或次日惩罚性节食。"""
    return {
        "rebalance": RebalanceSuggestion(
            action="gentle_recovery",
            message=_GENTLE_RECOVERY_MESSAGE,
        )
    }


def _is_valid_rebalance_draft(
    draft: RebalanceMealDraft,
    allowed_food_ids: set[str],
    remaining_meal_types: list[MealType],
) -> bool:
    """校验 LLM 草案是否严格锚定安全食材白名单且仅包含合法剩余餐次。"""
    allowed_meals = set(remaining_meal_types)
    if not draft.meals:
        return False
    for meal in draft.meals:
        if meal.meal_type not in allowed_meals or not meal.foods:
            return False
        for item in meal.foods:
            if item.food_id not in allowed_food_ids:
                return False
    return True


def _build_deterministic_rebalance(state: DietRebalanceState) -> list[MealItem]:
    """纯代码确定性再平衡兜底：严格在安全食材池内优先分配高蛋白低脂组合，保证 ≤ 剩余预算。"""
    foods = [f for f in state.available_foods if f.kcal_per_100g > 0]
    meal_types = state.remaining_meal_types
    rem_kcal = max(0.0, state.budget.remaining_calories or 0.0)
    rem_protein = max(0.0, state.budget.remaining_protein_g or 0.0)
    if not foods or not meal_types or rem_kcal <= 0:
        return []

    meal_count = len(meal_types)
    # 留出 2% 余量吸收单品四舍五入，确保精算总热量严格 ≤ remaining_calories
    per_meal_cap = (rem_kcal * 0.98) / meal_count

    proteins = [f for f in foods if f.category == "protein"]
    protein_pool = proteins or foods
    protein_pool.sort(
        key=lambda f: (
            -f.protein_per_100g / max(f.kcal_per_100g, 1.0),
            f.fat_per_100g,
            f.food_id,
        )
    )
    pro_food = protein_pool[0]

    vegs = [f for f in foods if f.category == "vegetable"]
    vegs.sort(key=lambda f: (f.kcal_per_100g, f.food_id))
    veg_food = vegs[0] if vegs else None

    carbs = [f for f in foods if f.category == "carbs"]
    carbs.sort(key=lambda f: (f.fat_per_100g, -f.protein_per_100g, f.food_id))
    carb_food = carbs[0] if carbs else None

    veg_g = 0.0
    veg_kcal = 0.0
    if veg_food is not None:
        for cand_g in (150.0, 100.0):
            cand_kcal = veg_food.kcal_per_100g * (cand_g / 100.0)
            if cand_kcal <= per_meal_cap * 0.20:
                veg_g = cand_g
                veg_kcal = cand_kcal
                break

    rem_after_veg = max(0.0, per_meal_cap - veg_kcal)
    pro_budget_ratio = 0.85 if carb_food is not None else 1.0
    max_pro_g = min(500.0, (rem_after_veg * pro_budget_ratio / pro_food.kcal_per_100g) * 100.0)
    if pro_food.protein_per_100g > 0 and rem_protein > 0:
        desired_pro_g = ((rem_protein / meal_count) / pro_food.protein_per_100g) * 100.0
    else:
        desired_pro_g = (rem_after_veg * 0.65 / pro_food.kcal_per_100g) * 100.0

    # 确保蛋白质克重在可行预算内且大于 0
    pro_g = round(min(max_pro_g, max(desired_pro_g, min(40.0, max_pro_g))), 1)
    if pro_g <= 0:
        pro_g = round(max(1.0, (rem_after_veg / pro_food.kcal_per_100g) * 100.0), 1)
    pro_kcal = pro_food.kcal_per_100g * (pro_g / 100.0)

    rem_for_carb = max(0.0, per_meal_cap - veg_kcal - pro_kcal)
    carb_g = 0.0
    if carb_food is not None and rem_for_carb >= 20.0:
        carb_g = round(min(500.0, (rem_for_carb / carb_food.kcal_per_100g) * 100.0), 1)
        if carb_g < 15.0:
            carb_g = 0.0

    meals_draft: list[MealDraft] = []
    for meal_type in meal_types:
        items = [
            MealFoodDraft(
                food_id=pro_food.food_id,
                grams=pro_g,
                prep_note="水煮或少油清烹（高蛋白控脂）",
            )
        ]
        if carb_food is not None and carb_g > 0:
            items.append(
                MealFoodDraft(
                    food_id=carb_food.food_id,
                    grams=carb_g,
                    prep_note="按剩余热量精准控量",
                )
            )
        if veg_food is not None and veg_g > 0:
            items.append(
                MealFoodDraft(
                    food_id=veg_food.food_id,
                    grams=veg_g,
                    prep_note="白灼增加饱腹感",
                )
            )
        meals_draft.append(MealDraft(meal_type=meal_type, foods=items))

    computed, _ = compute_diet_totals(
        DietPlanDraft(meals=meals_draft),
        target_calories=rem_kcal,
    )
    if computed.actual_calories > rem_kcal and computed.actual_calories > 0:
        scale = (rem_kcal * 0.98) / computed.actual_calories
        scaled_meals = [
            MealDraft(
                meal_type=meal.meal_type,
                foods=[
                    MealFoodDraft(
                        food_id=item.food_id,
                        grams=max(1.0, round(item.grams * scale, 1)),
                        prep_note=item.prep_note,
                    )
                    for item in meal.foods
                ],
            )
            for meal in meals_draft
        ]
        computed, _ = compute_diet_totals(
            DietPlanDraft(meals=scaled_meals),
            target_calories=rem_kcal,
        )
    return computed.meals


async def rebalance_dietitian(
    state: DietRebalanceState,
    config: RunnableConfig | None = None,
) -> dict[str, Any]:
    """剩余餐次动态再平衡专家节点：LLM 结构化配餐 + 零泄露/预算硬校验 + 确定性兜底。"""
    remaining_calories = state.budget.remaining_calories or 0.0
    if not state.available_foods or not state.remaining_meal_types or remaining_calories <= 0:
        return gentle_recovery(state)

    remaining_protein_g = max(0.0, state.budget.remaining_protein_g or 0.0)
    payload = {
        "remaining_calories": remaining_calories,
        "remaining_protein_g": remaining_protein_g,
        "remaining_meal_types": list(state.remaining_meal_types),
        "available_foods": [f.model_dump() for f in state.available_foods],
    }

    allowed_food_ids = {f.food_id for f in state.available_foods}
    suggested_meals: list[MealItem] | None = None
    rationale = ""
    is_fallback = False

    try:
        llm = get_node_llm(config, task_type="text", temperature=0.2)
        planner = llm.with_structured_output(RebalanceMealDraft)
        draft = await planner.ainvoke(
            [
                SystemMessage(content=_REBALANCE_SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ]
        )
        if isinstance(draft, RebalanceMealDraft) and _is_valid_rebalance_draft(
            draft, allowed_food_ids, state.remaining_meal_types
        ):
            computed, unknown_ids = compute_diet_totals(
                DietPlanDraft(meals=draft.meals),
                target_calories=remaining_calories,
            )
            if not unknown_ids and 0 < computed.actual_calories <= remaining_calories * 1.05:
                suggested_meals = computed.meals
                rationale = draft.rationale.strip()
    except Exception:
        suggested_meals = None

    if suggested_meals is None:
        is_fallback = True
        suggested_meals = _build_deterministic_rebalance(state)
        if not suggested_meals:
            return gentle_recovery(state)
        message = (
            f"本餐热量偏高，系统已启用安全兜底再平衡方案，"
            f"将今日剩余 {remaining_calories:.0f} kcal 预算优先分配给高蛋白低脂食材。"
        )
    else:
        message = (
            rationale
            or f"本餐热量偏高，已按今日剩余 {remaining_calories:.0f} kcal 预算调整后续餐次。"
        )

    return {
        "rebalance": RebalanceSuggestion(
            action="rebalance_remaining_meals",
            message=message,
            suggested_meals=suggested_meals,
            is_fallback=is_fallback,
        )
    }


def _route_after_budget_gate(state: DietRebalanceState) -> str:
    status = state.budget.budget_status
    if status in ("no_plan", "on_track"):
        return END
    if status == "exceeded_no_remaining_meals":
        return "gentle_recovery"
    return "rebalance_dietitian"


def build_vision_diet_rebalance_graph():
    """组装链路二动态预算再平衡子图（单次运行，无需 Checkpointer）。"""
    builder = StateGraph(DietRebalanceState)
    builder.add_node("budget_gate", budget_gate)
    builder.add_node("gentle_recovery", gentle_recovery)
    builder.add_node("rebalance_dietitian", rebalance_dietitian)

    builder.add_edge(START, "budget_gate")
    builder.add_conditional_edges(
        "budget_gate",
        _route_after_budget_gate,
        {
            END: END,
            "gentle_recovery": "gentle_recovery",
            "rebalance_dietitian": "rebalance_dietitian",
        },
    )
    builder.add_edge("gentle_recovery", END)
    builder.add_edge("rebalance_dietitian", END)
    return builder.compile()
