import base64
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from app.common.exceptions import AppException, ErrorCode
from app.schemas.diet import (
    CookingMethod,
    DetectedFoodDraft,
    LoggingPrecision,
    MealEstimatePreview,
    MealFoodEstimate,
    NutritionLabelDraft,
    RoughPreset,
    RoughTextParseDraft,
    VisionMealAnalysisDraft,
)
from app.schemas.fitness import MealType
from app.tools.catalog import get_food_map, load_foods

KJ_PER_KCAL = 4.184

_COOKING_OIL_GRAMS: dict[CookingMethod, float] = {
    "steamed_boiled": 0.0,
    "stir_fried": 8.0,
    "braised_fried": 15.0,
}

_MAX_AUTO_COOKING_OIL_GRAMS = 30.0

# 未命中标准食物库时的保守兜底营养密度（每 100g：kcal, protein_g, carbs_g, fat_g）
_UNMATCHED_FALLBACK_PER_100G: tuple[float, float, float, float] = (160.0, 8.0, 18.0, 6.0)

_MEAL_SHARE: dict[MealType, float] = {
    "breakfast": 0.25,
    "lunch": 0.35,
    "dinner": 0.30,
    "snack": 0.10,
}

# 快捷粗放估算档位：(热量倍率, 蛋白热量占比, 碳水热量占比, 脂肪热量占比, 中文展示名称)
_PRESET_MULTIPLIER: dict[RoughPreset, tuple[float, float, float, float, str]] = {
    "light_normal": (1.0, 0.28, 0.47, 0.25, "清淡正常餐（估算）"),
    "oily_takeout": (1.25, 0.20, 0.45, 0.35, "偏油外食餐（估算）"),
    "indulgent_feast": (1.60, 0.18, 0.42, 0.40, "放纵大餐（估算）"),
}

_COOKING_METHOD_LABELS: dict[CookingMethod, str] = {
    "steamed_boiled": "蒸煮/白灼",
    "stir_fried": "常规炒制",
    "braised_fried": "红烧/油炸",
}

_VISION_SYSTEM_PROMPT = """你是 Pulse-Coach 多模态饮食识别助手。
请仔细观察图片并判断场景类型（scene_type）：
1. 若图片主体是食品营养成分表，选择 scene_type="nutrition_label"，
   准确读取产品名称、基准克重、能量数值与原始单位（kJ 或 kcal）、蛋白质、碳水、脂肪及实际摄入克重。
   严禁自行换算 kJ 与 kcal，必须原样输出原始单位，由后端代码精算。
2. 若图片主体是成品餐盘，选择 scene_type="plated_meal"，
   优先将可见食材映射到给定标准食物目录中的 food_id（名称或别名均可对应）；
   目录中已有的成品菜（如宫保鸡丁、番茄炒蛋、黄焖鸡）整道映射为一条，不要再拆成原料；
   米饭、馒头等主食与菜品分开列出。未命中目录时 food_id 置为 null 并填写 unmatched_name。
   同时估算克重（estimated_grams）与烹饪方式（steamed_boiled / stir_fried / braised_fried），
   不要单独输出烹调油条目（后端会根据烹饪方式自动拆分）。"""

_ROUGH_TEXT_SYSTEM_PROMPT = """你是 Pulse-Coach 粗放饮食文本解析助手。
请将用户的自然语言饮食描述拆解为结构化食材草案（RoughTextParseDraft）：
1. 优先匹配给定标准食物目录中的 food_id（名称或别名均可对应）；
   目录中已有的成品菜整道映射为一条，不要再拆成原料；
   未命中目录时 food_id 置为 null 并填写 unmatched_name。
2. 结合常见餐饮份量估算克重（estimated_grams）与烹饪方式
   （steamed_boiled / stir_fried / braised_fried）。
3. 严禁自行计算总热量，不要单独输出烹调油条目（后端会按烹饪方式确定性拆分与精算）。"""


def _build_food_catalog_menu() -> str:
    """构建精简食物目录清单供 VLM/LLM 对齐 food_id。"""
    lines: list[str] = []
    for food in load_foods():
        alias_part = f"（又名：{'、'.join(food.aliases)}）" if food.aliases else ""
        lines.append(f"- {food.food_id}: {food.name}{alias_part}")
    return "\n".join(lines)


def calculate_nutrition_label_preview(
    label: NutritionLabelDraft,
    meal_type: MealType,
) -> MealEstimatePreview:
    """纯代码换算营养成分表（支持 kJ → kcal 精确转换与按实际摄入克重缩放）。"""
    kcal_per_basis = (
        label.energy_value / KJ_PER_KCAL if label.energy_unit == "kJ" else label.energy_value
    )
    ratio = label.consumed_grams / label.basis_grams

    calories = round(kcal_per_basis * ratio, 1)
    protein_g = round(label.protein_g * ratio, 1)
    carbs_g = round(label.carbs_g * ratio, 1)
    fat_g = round(label.fat_g * ratio, 1)

    item = MealFoodEstimate(
        food_id=None,
        name=label.product_name,
        grams=label.consumed_grams,
        calories=calories,
        protein_g=protein_g,
        carbs_g=carbs_g,
        fat_g=fat_g,
        confidence="high",
        is_cooking_oil=False,
        prep_note=f"营养成分表换算（原单位 {label.energy_unit}）",
    )

    return MealEstimatePreview(
        meal_type=meal_type,
        logging_precision="fine",
        scene_type="nutrition_label",
        items=[item],
        total_calories=calories,
        total_protein_g=protein_g,
        total_carbs_g=carbs_g,
        total_fat_g=fat_g,
        warnings=[],
    )


def build_plated_meal_preview(
    detected: list[DetectedFoodDraft],
    meal_type: MealType,
    *,
    logging_precision: LoggingPrecision = "fine",
    scene_type: Literal["plated_meal", "rough_text"] = "plated_meal",
    notes: str = "",
) -> MealEstimatePreview:
    """基于标准食物库精算餐盘/文本食材明细，并显式拆分中式烹饪隐性用油。"""
    food_map = get_food_map()
    items: list[MealFoodEstimate] = []
    warnings: list[str] = []
    oil_grams = 0.0

    if notes.strip():
        warnings.append(notes.strip())

    for draft in detected:
        scale = draft.estimated_grams / 100.0
        record = food_map.get(draft.food_id) if draft.food_id else None

        if record is not None:
            items.append(
                MealFoodEstimate(
                    food_id=record.food_id,
                    name=record.name,
                    grams=draft.estimated_grams,
                    calories=round(record.kcal_per_100g * scale, 1),
                    protein_g=round(record.protein_per_100g * scale, 1),
                    carbs_g=round(record.carbs_per_100g * scale, 1),
                    fat_g=round(record.fat_per_100g * scale, 1),
                    confidence=draft.confidence,
                    is_cooking_oil=False,
                    prep_note=_COOKING_METHOD_LABELS[draft.cooking_method],
                )
            )
        else:
            fb_kcal, fb_pro, fb_carbs, fb_fat = _UNMATCHED_FALLBACK_PER_100G
            fallback_name = (draft.unmatched_name or draft.food_id or "未识别菜品").strip()
            if not fallback_name:
                fallback_name = "未识别菜品"
            # ConfidenceLevel 受控词表最低档为 baseline（对应低置信度兜底估算）
            items.append(
                MealFoodEstimate(
                    food_id=None,
                    name=fallback_name,
                    grams=draft.estimated_grams,
                    calories=round(fb_kcal * scale, 1),
                    protein_g=round(fb_pro * scale, 1),
                    carbs_g=round(fb_carbs * scale, 1),
                    fat_g=round(fb_fat * scale, 1),
                    confidence="baseline",
                    is_cooking_oil=False,
                    prep_note=f"未命中标准库，保守估算（{_COOKING_METHOD_LABELS[draft.cooking_method]}）",
                )
            )
            warnings.append(
                f"菜品「{fallback_name}」未命中标准食物库，已按保守均值估算，"
                "如与实际出入较大，可放弃后用文字补充描述重新记录。"
            )

        # 成品菜的营养密度已含烹调用油，不再叠加隐性用油，避免重复计算
        if record is None or not record.includes_cooking_oil:
            oil_grams += _COOKING_OIL_GRAMS[draft.cooking_method]

    capped_oil = min(oil_grams, _MAX_AUTO_COOKING_OIL_GRAMS)
    if capped_oil > 0:
        oil_record = food_map["olive_oil"]
        oil_scale = capped_oil / 100.0
        items.append(
            MealFoodEstimate(
                food_id="olive_oil",
                name="估算烹调油",
                grams=round(capped_oil, 1),
                calories=round(oil_record.kcal_per_100g * oil_scale, 1),
                protein_g=round(oil_record.protein_per_100g * oil_scale, 1),
                carbs_g=round(oil_record.carbs_per_100g * oil_scale, 1),
                fat_g=round(oil_record.fat_per_100g * oil_scale, 1),
                confidence="medium",
                is_cooking_oil=True,
                prep_note="按烹饪方式自动拆分的隐性用油",
            )
        )

    if logging_precision == "rough":
        warnings.append("粗放估算记录仅用于当日预算跟踪，不参与周度自适应 TDEE 校准。")

    return MealEstimatePreview(
        meal_type=meal_type,
        logging_precision=logging_precision,
        scene_type=scene_type,
        items=items,
        total_calories=round(sum(item.calories for item in items), 1),
        total_protein_g=round(sum(item.protein_g for item in items), 1),
        total_carbs_g=round(sum(item.carbs_g for item in items), 1),
        total_fat_g=round(sum(item.fat_g for item in items), 1),
        warnings=warnings,
    )


def estimate_rough_preset(
    meal_type: MealType,
    preset: RoughPreset,
    target_calories: float | None = None,
) -> MealEstimatePreview:
    """纯 0-Token 快捷档位粗放估算（不触发 LLM，不污染周度 TDEE 校准）。"""
    base_daily = (
        target_calories if (target_calories is not None and target_calories > 0) else 2000.0
    )
    multiplier, p_ratio, c_ratio, f_ratio, label = _PRESET_MULTIPLIER[preset]

    meal_kcal = round(base_daily * _MEAL_SHARE[meal_type] * multiplier, 1)
    protein_g = round(meal_kcal * p_ratio / 4.0, 1)
    carbs_g = round(meal_kcal * c_ratio / 4.0, 1)
    fat_g = round(meal_kcal * f_ratio / 9.0, 1)

    item = MealFoodEstimate(
        food_id=None,
        name=label,
        grams=350.0,
        calories=meal_kcal,
        protein_g=protein_g,
        carbs_g=carbs_g,
        fat_g=fat_g,
        confidence="baseline",
        is_cooking_oil=False,
        prep_note="0-Token 快捷档位估算",
    )

    return MealEstimatePreview(
        meal_type=meal_type,
        logging_precision="rough",
        scene_type="rough_preset",
        items=[item],
        total_calories=meal_kcal,
        total_protein_g=protein_g,
        total_carbs_g=carbs_g,
        total_fat_g=fat_g,
        warnings=["粗放估算记录仅用于当日预算跟踪，不参与周度自适应 TDEE 校准。"],
    )


def recompute_confirmed_items(
    items: list[MealFoodEstimate],
) -> tuple[list[MealFoodEstimate], float, float, float, float]:
    """入账前服务端权威重算：标准库食材严格按克重重算宏量，防客户端篡改汇总值。"""
    food_map = get_food_map()
    recomputed: list[MealFoodEstimate] = []

    for item in items:
        record = food_map.get(item.food_id) if item.food_id else None
        if record is not None:
            scale = item.grams / 100.0
            recomputed.append(
                item.model_copy(
                    update={
                        "name": item.name if item.is_cooking_oil else record.name,
                        "calories": round(record.kcal_per_100g * scale, 1),
                        "protein_g": round(record.protein_per_100g * scale, 1),
                        "carbs_g": round(record.carbs_per_100g * scale, 1),
                        "fat_g": round(record.fat_per_100g * scale, 1),
                    }
                )
            )
        else:
            recomputed.append(
                item.model_copy(
                    update={
                        "food_id": None,
                        "calories": round(item.calories, 1),
                        "protein_g": round(item.protein_g, 1),
                        "carbs_g": round(item.carbs_g, 1),
                        "fat_g": round(item.fat_g, 1),
                    }
                )
            )

    total_kcal = round(sum(item.calories for item in recomputed), 1)
    total_pro = round(sum(item.protein_g for item in recomputed), 1)
    total_carbs = round(sum(item.carbs_g for item in recomputed), 1)
    total_fat = round(sum(item.fat_g for item in recomputed), 1)
    return recomputed, total_kcal, total_pro, total_carbs, total_fat


async def analyze_meal_photo(
    image_bytes: bytes,
    mime_type: str,
    meal_type: MealType,
    llm: BaseChatModel,
) -> MealEstimatePreview:
    """调用多模态 VLM 识别餐盘或营养成分表，并由后端确定性精算为预览契约。"""
    catalog_menu = _build_food_catalog_menu()
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime_type};base64,{b64}"

    analyzer = llm.with_structured_output(VisionMealAnalysisDraft)
    try:
        draft = await analyzer.ainvoke(
            [
                SystemMessage(content=_VISION_SYSTEM_PROMPT),
                HumanMessage(
                    content=[
                        {
                            "type": "text",
                            "text": (
                                f"餐次：{meal_type}\n"
                                f"标准食物目录（food_id: 名称）：\n{catalog_menu}\n"
                                "请分析图片并输出结构化餐食草案。"
                            ),
                        },
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ]
                ),
            ]
        )
    except AppException:
        raise
    except Exception as exc:
        raise AppException(ErrorCode.UPSTREAM_LLM_ERROR, f"餐食图片视觉识别失败: {exc}") from exc

    if not isinstance(draft, VisionMealAnalysisDraft):
        raise AppException(ErrorCode.UPSTREAM_LLM_ERROR, "视觉模型未返回合法的餐食分析草案")

    if draft.scene_type == "nutrition_label" and draft.nutrition_label is not None:
        return calculate_nutrition_label_preview(draft.nutrition_label, meal_type)

    return build_plated_meal_preview(
        draft.detected_foods,
        meal_type,
        logging_precision="fine",
        scene_type="plated_meal",
        notes=draft.notes,
    )


async def estimate_rough_meal_text(
    text: str,
    meal_type: MealType,
    llm: BaseChatModel,
) -> MealEstimatePreview:
    """调用 LLM 将自然语言饮食描述解析为标准食材草案，再由后端精算粗放预览。"""
    catalog_menu = _build_food_catalog_menu()
    parser = llm.with_structured_output(RoughTextParseDraft)
    try:
        draft = await parser.ainvoke(
            [
                SystemMessage(content=_ROUGH_TEXT_SYSTEM_PROMPT),
                HumanMessage(
                    content=(
                        f"餐次：{meal_type}\n"
                        f"用户描述：{text.strip()}\n"
                        f"标准食物目录（food_id: 名称）：\n{catalog_menu}\n"
                        "请输出结构化食材草案。"
                    )
                ),
            ]
        )
    except AppException:
        raise
    except Exception as exc:
        raise AppException(ErrorCode.UPSTREAM_LLM_ERROR, f"自然语言餐食解析失败: {exc}") from exc

    if not isinstance(draft, RoughTextParseDraft):
        raise AppException(ErrorCode.UPSTREAM_LLM_ERROR, "模型未返回合法的粗放餐食解析草案")

    return build_plated_meal_preview(
        draft.items,
        meal_type,
        logging_precision="rough",
        scene_type="rough_text",
        notes=draft.notes,
    )
