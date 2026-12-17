from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# =============================================================================
# 1. 受控词表与核心业务枚举 (Controlled Vocabulary / Taxonomy)
# =============================================================================

GoalType = Literal[
    "fat_loss",  # 减脂：降体脂、优先保肌
    "weight_loss",  # 科学减重：温和缺口 + 强制低冲击
    "hypertrophy",  # 增肌：容量优先
    "recomposition",  # 体型重组：维持热量 + 渐进抗阻
    "strength",  # 绝对力量：大重量 + 长组间休息
    "endurance_longevity",  # 体能与长寿：极化有氧 + 功能性力量
]

UserMode = Literal["casual", "standard", "pro"]
TrainingLevel = Literal["novice", "intermediate", "advanced"]
ConfidenceLevel = Literal["high", "medium", "baseline"]
ImpactLevel = Literal["low", "medium", "high"]
# 动作计量方式：reps=按次数，timed=按时长（平板支撑、静蹲、有氧器械等）
ExerciseMeasure = Literal["reps", "timed"]
CookingCondition = Literal["self_cook", "eat_out", "dorm_minimal"]
MealType = Literal["breakfast", "lunch", "dinner", "snack"]

EquipmentTag = Literal[
    "bodyweight",
    "yoga_mat",
    "dumbbell",
    "kettlebell",
    "resistance_band",
    "pull_up_bar",
    "bench",
    "barbell",
    "cable_machine",
    "gym_machine",
    "cardio_machine",
]

InjuryTag = Literal[
    "knee_pain",
    "lower_back_pain",
    "shoulder_impingement",
    "wrist_pain",
    "ankle_instability",
    "neck_strain",
    "elbow_tendinitis",
]

MedicalRedFlag = Literal[
    "chest_pain_or_dizziness",
    "uncontrolled_hypertension",
    "recent_surgery_or_fracture",
    "pregnancy_high_risk",
    "severe_cardiopulmonary_disease",
]

DietaryRestrictionTag = Literal[
    "peanut_allergy",
    "tree_nut_allergy",
    "seafood_allergy",
    "dairy_intolerance",
    "egg_allergy",
    "soy_allergy",
    "gluten_free",
    "vegetarian",
    "vegan",
    "halal",
]

MuscleGroup = Literal[
    "chest",
    "back",
    "shoulders",
    "biceps",
    "triceps",
    "quads",
    "hamstrings",
    "glutes",
    "calves",
    "core",
]


# =============================================================================
# 2. 用户画像与策略契约 (Profile, Policy & Validation)
# =============================================================================


class UserProfile(BaseModel):
    """分层用户画像。

    约定：所有可选采集项默认 None 表示“尚未采集”，与明确为空（[]）严格区分，
    防止静默默认值污染代谢降级链或绕过医疗安全筛查。
    """

    # --- Tier 1：零门槛基础层（唯一阻塞建档的必填集合） ---
    gender: Literal["male", "female"] | None = Field(default=None, description="生理性别")
    age: int | None = Field(default=None, ge=12, le=100, description="年龄")
    height_cm: float | None = Field(default=None, gt=100, lt=250, description="身高（厘米）")
    weight_kg: float | None = Field(default=None, gt=25, lt=300, description="体重（公斤）")
    goal: GoalType | None = Field(default=None, description="核心训练目标")
    days_per_week: int | None = Field(default=None, ge=1, le=7, description="每周可训练天数")
    equipment: list[EquipmentTag] | None = Field(
        default=None, description="可用器材受控标签；纯徒手填 ['bodyweight']"
    )
    injuries: list[InjuryTag] | None = Field(
        default=None, description="伤病禁忌受控标签；无伤病显式填 []"
    )
    medical_red_flags: list[MedicalRedFlag] | None = Field(
        default=None, description="医疗高危熔断标签；无高危项显式填 []"
    )
    parq_confirmed: bool | None = Field(
        default=None, description="是否已显式完成 PAR-Q+ 医疗高危红线确认"
    )
    timezone: str | None = Field(default=None, description="IANA 时区，如 Asia/Shanghai")

    # --- Tier 2：辅助层（不阻塞首日建档，支持多轮渐进补全） ---
    body_fat_pct: float | None = Field(default=None, ge=3, le=60, description="体脂率（%）")
    waist_cm: float | None = Field(default=None, ge=50, le=150, description="腰围（厘米）")
    neck_cm: float | None = Field(default=None, ge=20, le=60, description="颈围（厘米）")
    hip_cm: float | None = Field(
        default=None, ge=50, le=180, description="臀围（厘米），女性海军体脂公式必填"
    )
    training_level: TrainingLevel = Field(default="novice", description="训练水平")
    activity_level: Literal["sedentary", "light", "moderate", "active"] | None = Field(
        default=None, description="日常活动水平；None 表示未采集"
    )
    session_minutes: int | None = Field(
        default=None, ge=10, le=180, description="单次可用训练时长（分钟）"
    )
    preferred_training_time: str | None = Field(
        default=None,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="偏好训练开始时间（本地时间 HH:MM，为空默认 19:00）",
    )
    baseline_sleep_hours: float | None = Field(
        default=None, ge=3, le=14, description="基线睡眠时长（小时）"
    )
    stress_level: Literal["low", "medium", "high"] | None = Field(
        default=None, description="日常压力等级"
    )
    dietary_restrictions: list[DietaryRestrictionTag] | None = Field(
        default=None, description="饮食禁忌与过敏原受控标签"
    )
    cooking_condition: CookingCondition = Field(default="self_cook", description="烹饪条件")
    meal_pattern: (
        Literal["three_meals", "two_meals", "intermittent_fasting", "irregular"] | None
    ) = Field(default=None, description="习惯餐次")
    user_mode: UserMode = Field(default="standard", description="交互认知档位")
    raw_notes: str = Field(default="", description="未命中受控词表的原始补充备注")


class GoalPolicy(BaseModel):
    """确定性目标策略对象（只读），由 StrategyAndToolsNode 生成并驱动下游过滤与校验。"""

    model_config = ConfigDict(frozen=True)

    goal: GoalType
    calorie_delta_pct: float = Field(ge=-0.25, le=0.20, description="相对 TDEE 的热量盈亏比例")
    protein_g_per_kg: float = Field(ge=1.0, le=3.0, description="每公斤体重蛋白质目标克数")
    require_low_impact: bool = Field(default=False, description="是否强制过滤高冲击动作")
    min_rest_seconds: int = Field(default=60, ge=30, le=300, description="组间休息下限（秒）")
    weekly_sets_range: tuple[int, int] = Field(default=(10, 16), description="单肌群周有效组数区间")
    calorie_floor: Literal["bmr", "tdee"] | None = Field(
        default=None, description="每日热量下限基准"
    )
    weekly_weight_change_pct_range: tuple[float, float] | None = Field(
        default=None, description="周体重变化速率区间（占体重比例）"
    )
    max_weekly_cardio_increase_pct: float | None = Field(
        default=None, ge=0, le=0.5, description="周有氧量增幅上限"
    )


class MacroTargets(BaseModel):
    """每日三大宏量营养素目标（纯代码计算产出）。"""

    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)


class ValidationIssue(BaseModel):
    """主教练校验失败条目，携带定向重跑路由目标。"""

    target: Literal["workout", "diet", "both"] = Field(description="需要定向重跑的专家分支")
    code: str = Field(description="确定性规则码，如 INVALID_EXERCISE_ID / CALORIE_OUT_OF_RANGE")
    message: str = Field(description="给对应专家的精确纠偏指令")


# =============================================================================
# 3. 三锚定候选池条目 (注入 Prompt 的精简上下文)
# =============================================================================


class ExerciseCandidate(BaseModel):
    """动作候选池精简条目。"""

    exercise_id: str
    name: str
    primary_muscles: list[MuscleGroup] = Field(default_factory=list)
    measure: ExerciseMeasure = Field(
        default="reps", description="reps=只填次数；timed=只填 duration_seconds"
    )
    suggested_duration_seconds: int | None = Field(
        default=None, description="计时型动作的建议每组时长（秒）"
    )


class FoodCandidate(BaseModel):
    """食物候选池精简条目（提供每 100g 密度供配餐参考，实际热量仍由后端代码精算）。"""

    food_id: str
    name: str
    category: str
    kcal_per_100g: float = Field(ge=0)
    protein_per_100g: float = Field(ge=0)
    carbs_per_100g: float = Field(ge=0)
    fat_per_100g: float = Field(ge=0)


class EvidenceItem(BaseModel):
    """循证库检索条目（入库与状态存储结构）。"""

    evidence_id: str
    citation: str
    doi: str
    applicable_goals: list[GoalType] = Field(default_factory=list)
    population: list[TrainingLevel] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    conclusion: str


class EvidenceCitation(BaseModel):
    """校验通过后确定性回填给前端的循证引文。"""

    evidence_id: str
    citation: str
    doi: str
    conclusion: str


# =============================================================================
# 4. 训练计划：Draft DTO (LLM 输出) vs Domain DTO (后端回填)
# =============================================================================


class ExerciseDraft(BaseModel):
    """供 WorkoutPlannerNode 结构化输出的精简单动作草案。"""

    exercise_id: str = Field(description="必须严格来自 available_exercises 的唯一 ID")
    sets: int = Field(ge=1, le=10, description="训练组数")
    reps_min: int | None = Field(default=None, ge=1, le=50, description="每组次数下限")
    reps_max: int | None = Field(default=None, ge=1, le=50, description="每组次数上限")
    duration_seconds: int | None = Field(default=None, ge=5, le=600, description="计时动作每组秒数")
    rest_seconds: int = Field(default=60, ge=15, le=600, description="组间休息秒数")
    coach_note: str = Field(default="", description="结合用户目标或伤病的发力提示")

    @model_validator(mode="after")
    def _validate_reps_xor_duration(self) -> Self:
        if (self.reps_min is None) != (self.reps_max is None):
            raise ValueError("reps_min 与 reps_max 必须成对填写或同时留空")
        has_reps = self.reps_min is not None
        if has_reps == (self.duration_seconds is not None):
            raise ValueError("reps_min/reps_max 与 duration_seconds 必须二选一")
        if (
            self.reps_min is not None
            and self.reps_max is not None
            and self.reps_min > self.reps_max
        ):
            raise ValueError("reps_min 不能大于 reps_max")
        return self


class ExerciseItem(ExerciseDraft):
    """HydrationNode 回填后的完整训练动作契约（含周级渐进写入的可选目标重量与进阶备注）。"""

    name: str = ""
    required_equipment: list[EquipmentTag] = Field(default_factory=list)
    demo_images: list[str] = Field(default_factory=list)
    target_muscles: list[MuscleGroup] = Field(default_factory=list)
    target_weight_kg: float | None = Field(
        default=None, ge=0, le=500, description="下周目标负重（kg，由周级渐进计算写入）"
    )
    target_note: str | None = Field(
        default=None, description="下周目标提示（如徒手次数达上限时建议换进阶变式动作）"
    )
    base_reps_max: int | None = Field(
        default=None, ge=1, le=50, description="徒手动作初始 reps_max 基线，用于限制 +4 封顶"
    )


class DailyWorkoutDraft(BaseModel):
    """供 LLM 输出的单日训练草案。"""

    day_index: int = Field(ge=1, le=7, description="训练日序号，1=周一")
    focus: str = Field(description="当日目标肌群或训练重点")
    exercises: list[ExerciseDraft] = Field(default_factory=list)


class DailyWorkout(BaseModel):
    """对外与入库的单日训练计划。"""

    day_index: int = Field(ge=1, le=7)
    focus: str
    exercises: list[ExerciseItem] = Field(default_factory=list)
    status: Literal["pending", "completed", "adjusted", "skipped_recovery"] = "pending"
    rpe_score: int | None = Field(default=None, ge=1, le=10)


class WorkoutPlanDraft(BaseModel):
    """供 WorkoutPlannerNode 结构化输出的周训练草案。"""

    summary: str = Field(description="训练计划思路说明")
    weekly_schedule: list[DailyWorkoutDraft] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list, description="引用的循证 ID 列表")


class WorkoutPlan(BaseModel):
    """HydrationNode 回填后的完整周训练计划。"""

    summary: str
    weekly_schedule: list[DailyWorkout] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    citations: list[EvidenceCitation] = Field(default_factory=list)


# =============================================================================
# 5. 饮食计划：Draft DTO (仅锚定 food_id + 克重) vs Domain DTO (代码精算宏量)
# =============================================================================


class MealFoodDraft(BaseModel):
    """供 DietitianNode 输出的单食材草案，严禁模型自行口算热量与宏量。"""

    food_id: str = Field(description="必须严格来自 available_foods 的唯一 ID")
    grams: float = Field(gt=0, le=2000, description="食材克重（g）")
    prep_note: str = Field(default="", description="简要烹饪或搭配说明")


class MealFoodItem(MealFoodDraft):
    """后端按 data/foods.json 确定性回填与计算后的单食材明细。"""

    name: str
    calories: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)


class MealDraft(BaseModel):
    """供 LLM 输出的单餐草案。"""

    meal_type: MealType
    foods: list[MealFoodDraft] = Field(default_factory=list)


class MealItem(BaseModel):
    """后端确定性汇总后的单餐营养明细（供链路二按餐扣减预算）。"""

    meal_type: MealType
    foods: list[MealFoodItem] = Field(default_factory=list)
    calories: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)


class DietPlanDraft(BaseModel):
    """供 DietitianNode 结构化输出的每日饮食草案。"""

    meals: list[MealDraft] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list, description="引用的循证 ID 列表")


class DietPlan(BaseModel):
    """后端代码精算并回填引文后的完整每日饮食计划。"""

    target_calories: float = Field(ge=0, description="钳位后的每日目标总热量（kcal）")
    actual_calories: float = Field(ge=0, description="按食材克重代码精算的实际总热量（kcal）")
    protein_g: float = Field(ge=0, description="实际总蛋白质（g）")
    carbs_g: float = Field(ge=0, description="实际总碳水化合物（g）")
    fat_g: float = Field(ge=0, description="实际总脂肪（g）")
    meals: list[MealItem] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    citations: list[EvidenceCitation] = Field(default_factory=list)
