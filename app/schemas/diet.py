from datetime import date
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from app.schemas.fitness import ConfidenceLevel, MealDraft, MealItem, MealType

# =============================================================================
# 1. 受控词表与饮食日志枚举 (Diet Logging & Rebalance Taxonomy)
# =============================================================================

CookingMethod = Literal["steamed_boiled", "stir_fried", "braised_fried"]
LoggingPrecision = Literal["fine", "rough"]
RoughPreset = Literal["light_normal", "oily_takeout", "indulgent_feast"]
BudgetStatus = Literal["no_plan", "on_track", "exceeded", "exceeded_no_remaining_meals"]
RebalanceAction = Literal["none", "rebalance_remaining_meals", "gentle_recovery"]


# =============================================================================
# 2. VLM / LLM 结构化输出草案 (Draft DTOs for with_structured_output)
# =============================================================================


class DetectedFoodDraft(BaseModel):
    """VLM 视觉识图或粗放文本解析产出的单食材草案。"""

    food_id: str | None = Field(
        default=None, description="来自 data/foods.json 的唯一 ID，未命中时为 None"
    )
    unmatched_name: str | None = Field(default=None, description="未命中标准食物库时的兜底食材名称")
    estimated_grams: float = Field(gt=0, le=2000, description="估算克重（g）")
    cooking_method: CookingMethod = Field(default="steamed_boiled", description="烹饪方式")
    confidence: ConfidenceLevel = Field(default="medium", description="识别置信度")

    @model_validator(mode="after")
    def _validate_food_identity(self) -> Self:
        has_food_id = bool(self.food_id and self.food_id.strip())
        has_unmatched_name = bool(self.unmatched_name and self.unmatched_name.strip())
        if not has_food_id and not has_unmatched_name:
            raise ValueError("food_id 与 unmatched_name 至少填写一项且不能为空白")
        return self


class NutritionLabelDraft(BaseModel):
    """VLM 识别的预包装食品营养成分表草案。"""

    product_name: str = Field(min_length=1, description="预包装食品名称")
    basis_grams: float = Field(gt=0, le=2000, description="营养成分表基准克重（如每 100g 或每份）")
    energy_value: float = Field(ge=0, description="标签标示能量数值")
    energy_unit: Literal["kJ", "kcal"] = Field(description="标签能量单位")
    protein_g: float = Field(ge=0, description="基准克重对应蛋白质（g）")
    carbs_g: float = Field(ge=0, description="基准克重对应碳水化合物（g）")
    fat_g: float = Field(ge=0, description="基准克重对应脂肪（g）")
    consumed_grams: float = Field(gt=0, le=2000, description="实际摄入克重（g）")


class VisionMealAnalysisDraft(BaseModel):
    """VLM 多模态餐食分析结构化草案（支持成品餐盘与营养成分表双场景）。"""

    scene_type: Literal["plated_meal", "nutrition_label"]
    detected_foods: list[DetectedFoodDraft] = Field(default_factory=list)
    nutrition_label: NutritionLabelDraft | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _validate_scene_payload(self) -> Self:
        if self.scene_type == "nutrition_label" and self.nutrition_label is None:
            raise ValueError("scene_type 为 nutrition_label 时，nutrition_label 不能为空")
        if self.scene_type == "plated_meal" and not self.detected_foods:
            raise ValueError("scene_type 为 plated_meal 时，detected_foods 不能为空")
        return self


class RoughTextParseDraft(BaseModel):
    """粗放模式自然语言饮食描述解析草案。"""

    items: list[DetectedFoodDraft] = Field(min_length=1)
    notes: str = ""


class RebalanceMealDraft(BaseModel):
    """剩余餐次动态再平衡的 LLM 草案（仅输出 food_id 与克重，热量由后端精算）。"""

    meals: list[MealDraft] = Field(min_length=1)
    rationale: str = ""


# =============================================================================
# 3. 预览、确认入账与每日预算领域契约 (Preview, Confirm & Budget Domain DTOs)
# =============================================================================


class MealFoodEstimate(BaseModel):
    """后端代码精算后的单食材营养估算明细（含隐藏烹饪用油项）。"""

    food_id: str | None = None
    name: str = Field(min_length=1)
    grams: float = Field(gt=0, le=3000)
    calories: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)
    confidence: ConfidenceLevel = "high"
    is_cooking_oil: bool = False
    prep_note: str = ""


class MealEstimatePreview(BaseModel):
    """餐食估算预览契约（支持前端二次编辑后提交确认入账）。"""

    meal_type: MealType
    logging_precision: LoggingPrecision
    scene_type: Literal["plated_meal", "nutrition_label", "rough_preset", "rough_text"]
    items: list[MealFoodEstimate] = Field(default_factory=list)
    total_calories: float = Field(ge=0)
    total_protein_g: float = Field(ge=0)
    total_carbs_g: float = Field(ge=0)
    total_fat_g: float = Field(ge=0)
    warnings: list[str] = Field(default_factory=list)


class RoughMealRequest(BaseModel):
    """粗放记账请求：快捷档位 preset 与自然语言描述 text 二选一。"""

    meal_type: MealType
    preset: RoughPreset | None = None
    text: str | None = None

    @model_validator(mode="after")
    def _validate_preset_xor_text(self) -> Self:
        has_preset = self.preset is not None
        has_text = bool(self.text and self.text.strip())
        if has_preset == has_text:
            raise ValueError("preset 与非空 text 必须二选一")
        return self


class MealConfirmRequest(BaseModel):
    """确认入账请求（携带客户端幂等键 client_request_id 防重复扣减）。"""

    client_request_id: str = Field(min_length=4, max_length=128)
    meal_type: MealType
    logging_precision: LoggingPrecision
    local_date: date | None = None
    items: list[MealFoodEstimate] = Field(min_length=1)


class DailyBudgetSummary(BaseModel):
    """当日热量与宏量营养素预算汇总。"""

    local_date: date
    timezone: str
    target_calories: float | None = None
    target_protein_g: float | None = None
    target_carbs_g: float | None = None
    target_fat_g: float | None = None
    consumed_calories: float = Field(ge=0)
    consumed_protein_g: float = Field(ge=0)
    consumed_carbs_g: float = Field(ge=0)
    consumed_fat_g: float = Field(ge=0)
    remaining_calories: float | None = None
    remaining_protein_g: float | None = None
    remaining_carbs_g: float | None = None
    remaining_fat_g: float | None = None
    logged_meal_types: list[MealType] = Field(default_factory=list)
    budget_status: BudgetStatus


class RebalanceSuggestion(BaseModel):
    """超标后的动态预算再平衡或温和恢复建议。"""

    action: RebalanceAction
    message: str
    suggested_meals: list[MealItem] = Field(default_factory=list)
    is_fallback: bool = False


class MealConfirmResponse(BaseModel):
    """餐食确认入账响应（包含当日最新预算与动态再平衡建议）。"""

    log_id: str
    idempotent_replay: bool = False
    local_date: date
    meal_type: MealType
    logging_precision: LoggingPrecision
    calories: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)
    budget: DailyBudgetSummary
    rebalance: RebalanceSuggestion


class LoggedMealRecord(BaseModel):
    """单条已入账的餐食记录。"""

    log_id: str
    meal_type: MealType
    logging_precision: LoggingPrecision
    calories: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    carbs_g: float = Field(ge=0)
    fat_g: float = Field(ge=0)
    items: list[MealFoodEstimate] = Field(default_factory=list)


class TodayBudgetResponse(BaseModel):
    """当日预算与已记录餐食明细查询响应。"""

    budget: DailyBudgetSummary
    meals: list[LoggedMealRecord] = Field(default_factory=list)
