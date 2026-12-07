import math

from pydantic import BaseModel, ConfigDict

from app.schemas.fitness import ConfidenceLevel, GoalPolicy, GoalType, MacroTargets, UserProfile

_ACTIVITY_MULTIPLIERS: dict[str, float] = {
    "sedentary": 1.2,
    "light": 1.375,
    "moderate": 1.55,
    "active": 1.725,
}

# 六大目标的基础策略模板（与 ARCHITECTURE.md 4.4 节严格对齐）
_BASE_POLICIES: dict[GoalType, GoalPolicy] = {
    "fat_loss": GoalPolicy(
        goal="fat_loss",
        calorie_delta_pct=-0.18,
        protein_g_per_kg=2.0,
        require_low_impact=False,
        min_rest_seconds=60,
        weekly_sets_range=(10, 16),
        calorie_floor="bmr",
        weekly_weight_change_pct_range=(0.005, 0.01),
    ),
    "weight_loss": GoalPolicy(
        goal="weight_loss",
        calorie_delta_pct=-0.15,
        protein_g_per_kg=1.8,
        require_low_impact=True,
        min_rest_seconds=60,
        weekly_sets_range=(8, 14),
        calorie_floor="bmr",
        weekly_weight_change_pct_range=(0.005, 0.01),
    ),
    "hypertrophy": GoalPolicy(
        goal="hypertrophy",
        calorie_delta_pct=0.10,
        protein_g_per_kg=1.8,
        require_low_impact=False,
        min_rest_seconds=60,
        weekly_sets_range=(10, 20),
        weekly_weight_change_pct_range=(0.0025, 0.005),
    ),
    "recomposition": GoalPolicy(
        goal="recomposition",
        calorie_delta_pct=0.0,
        protein_g_per_kg=2.2,
        require_low_impact=False,
        min_rest_seconds=60,
        weekly_sets_range=(10, 18),
    ),
    "strength": GoalPolicy(
        goal="strength",
        calorie_delta_pct=0.05,
        protein_g_per_kg=1.8,
        require_low_impact=False,
        min_rest_seconds=180,
        weekly_sets_range=(8, 14),
    ),
    "endurance_longevity": GoalPolicy(
        goal="endurance_longevity",
        calorie_delta_pct=0.0,
        protein_g_per_kg=1.6,
        require_low_impact=False,
        min_rest_seconds=45,
        weekly_sets_range=(6, 12),
        max_weekly_cardio_increase_pct=0.10,
    ),
}


class MetabolismResult(BaseModel):
    """代谢与宏量计算确定性产出（只读）。"""

    model_config = ConfigDict(frozen=True)

    bmi: float
    bmr: float
    tdee_maintenance: float
    tdee_target: float
    macro_targets: MacroTargets
    data_confidence: ConfidenceLevel
    formula_used: str
    warnings: tuple[str, ...] = ()


def calculate_bmi(weight_kg: float, height_cm: float) -> float:
    return round(weight_kg / ((height_cm / 100.0) ** 2), 1)


def build_goal_policy(profile: UserProfile) -> tuple[GoalPolicy, list[str]]:
    """根据用户目标与体格特征实例化只读 GoalPolicy，并附带保护性告警。"""
    if profile.goal is None or profile.weight_kg is None or profile.height_cm is None:
        raise ValueError("生成 GoalPolicy 前必须具备 goal、weight_kg、height_cm")

    policy = _BASE_POLICIES[profile.goal]
    warnings: list[str] = []

    bmi = calculate_bmi(profile.weight_kg, profile.height_cm)
    if bmi >= 28.0 and not policy.require_low_impact:
        policy = policy.model_copy(update={"require_low_impact": True})
        warnings.append(f"当前 BMI={bmi} ≥ 28，已自动开启低冲击保护并过滤跳跃等高冲击动作。")

    if profile.goal == "recomposition" and profile.training_level == "advanced":
        low_bf_threshold = 12.0 if profile.gender == "male" else 20.0
        if profile.body_fat_pct is not None and profile.body_fat_pct < low_bf_threshold:
            warnings.append(
                "低体脂高阶训练者体型重组速率较慢，建议分周期交替执行微盈余增肌与减脂。"
            )

    return policy, warnings


def _estimate_navy_body_fat(profile: UserProfile) -> float | None:
    """美国海军体脂围度公式（男需腰/颈围，女需腰/颈/臀围）。"""
    if profile.height_cm is None or profile.waist_cm is None or profile.neck_cm is None:
        return None

    if profile.gender == "male":
        diff = profile.waist_cm - profile.neck_cm
        if diff <= 0:
            return None
        bf = (
            495.0 / (1.0324 - 0.19077 * math.log10(diff) + 0.15456 * math.log10(profile.height_cm))
            - 450.0
        )
    elif profile.gender == "female":
        if profile.hip_cm is None:
            return None
        diff = profile.waist_cm + profile.hip_cm - profile.neck_cm
        if diff <= 0:
            return None
        bf = (
            495.0 / (1.29579 - 0.35004 * math.log10(diff) + 0.22100 * math.log10(profile.height_cm))
            - 450.0
        )
    else:
        return None

    return max(3.0, min(60.0, bf))


def _calculate_bmr(profile: UserProfile) -> tuple[float, ConfidenceLevel, str]:
    """三级降级链计算基础代谢率（Katch-McArdle → 海军公式 → Mifflin-St Jeor）。"""
    assert profile.weight_kg is not None
    assert profile.height_cm is not None
    assert profile.age is not None
    assert profile.gender is not None

    if profile.body_fat_pct is not None:
        lbm = profile.weight_kg * (1.0 - profile.body_fat_pct / 100.0)
        return 370.0 + 21.6 * lbm, "high", "Katch-McArdle"

    navy_bf = _estimate_navy_body_fat(profile)
    if navy_bf is not None:
        lbm = profile.weight_kg * (1.0 - navy_bf / 100.0)
        return 370.0 + 21.6 * lbm, "medium", "US Navy + Katch-McArdle"

    gender_offset = 5.0 if profile.gender == "male" else -161.0
    bmr = 10.0 * profile.weight_kg + 6.25 * profile.height_cm - 5.0 * profile.age + gender_offset
    return bmr, "baseline", "Mifflin-St Jeor"


def calculate_metabolism(profile: UserProfile, policy: GoalPolicy) -> MetabolismResult:
    """计算 BMR、维护 TDEE、源头钳位后的目标热量及三大宏量目标。"""
    if (
        profile.gender is None
        or profile.age is None
        or profile.height_cm is None
        or profile.weight_kg is None
    ):
        raise ValueError("计算代谢前必须补齐 Tier 1 基础体格字段")

    warnings: list[str] = []
    bmi = calculate_bmi(profile.weight_kg, profile.height_cm)
    bmr_raw, bmr_confidence, formula_used = _calculate_bmr(profile)
    bmr = round(bmr_raw, 1)

    if profile.activity_level is None:
        multiplier = _ACTIVITY_MULTIPLIERS["sedentary"]
        confidence: ConfidenceLevel = "baseline"
        warnings.append("未采集日常活动水平，已按保守久坐系数估算并将置信度锁定为 baseline。")
    else:
        multiplier = _ACTIVITY_MULTIPLIERS[profile.activity_level]
        confidence = bmr_confidence

    tdee_maintenance = round(bmr * multiplier, 1)

    if policy.goal == "weight_loss":
        deficit = min(max(tdee_maintenance * 0.15, 300.0), 500.0)
        raw_target = tdee_maintenance - deficit
    else:
        raw_target = tdee_maintenance * (1.0 + policy.calorie_delta_pct)

    # 源头钳位铁律：避免“目标热量低于 BMR”导致下游营养师与校验器出现不可满足约束
    if policy.calorie_floor == "bmr" and raw_target < bmr:
        tdee_target = bmr
        warnings.append(
            f"受基础代谢下限保护（BMR={bmr:.0f} kcal），已自动收窄饮食缺口，"
            "建议配合增加日常步数（NEAT）。"
        )
    elif policy.calorie_floor == "tdee" and raw_target < tdee_maintenance:
        tdee_target = tdee_maintenance
    else:
        tdee_target = round(raw_target, 1)

    protein_g = round(profile.weight_kg * policy.protein_g_per_kg, 1)
    fat_g = round(max(profile.weight_kg * 0.8, (tdee_target * 0.25) / 9.0), 1)
    remaining_kcal = tdee_target - protein_g * 4.0 - fat_g * 9.0

    # 极端小热量目标下适度下调脂肪至 0.6 g/kg 下限，确保碳水目标非负合理
    if remaining_kcal < tdee_target * 0.15:
        fat_g = round(max(profile.weight_kg * 0.6, (tdee_target * 0.20) / 9.0), 1)
        remaining_kcal = tdee_target - protein_g * 4.0 - fat_g * 9.0

    carbs_g = round(max(remaining_kcal, 0.0) / 4.0, 1)

    return MetabolismResult(
        bmi=bmi,
        bmr=bmr,
        tdee_maintenance=tdee_maintenance,
        tdee_target=round(tdee_target, 1),
        macro_targets=MacroTargets(protein_g=protein_g, carbs_g=carbs_g, fat_g=fat_g),
        data_confidence=confidence,
        formula_used=formula_used,
        warnings=tuple(warnings),
    )
