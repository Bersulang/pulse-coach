import json
import re
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.agent.nodes.intake import UserProfilePatch
from app.channels.base import CoachCard, QuickAction
from app.schemas.fitness import (
    DailyWorkout,
    DietPlan,
    EquipmentTag,
    GoalType,
    InjuryTag,
    MedicalRedFlag,
    WorkoutPlan,
)

MAX_REVISION_ROUNDS = 3

GENDER_LABELS: dict[str, str] = {
    "male": "男",
    "female": "女",
}

GOAL_LABELS: dict[GoalType, str] = {
    "fat_loss": "减脂（降体脂、优先保肌）",
    "weight_loss": "科学减重（温和缺口 + 低冲击）",
    "hypertrophy": "增肌（容量优先）",
    "recomposition": "体型重组（维持热量 + 抗阻）",
    "strength": "绝对力量（大重量 + 长休）",
    "endurance_longevity": "体能与长寿（有氧 + 功能力量）",
}

EQUIPMENT_LABELS: dict[EquipmentTag, str] = {
    "bodyweight": "徒手（无器械）",
    "yoga_mat": "瑜伽垫",
    "dumbbell": "哑铃",
    "kettlebell": "壶铃",
    "resistance_band": "弹力带",
    "pull_up_bar": "引体向上杆",
    "bench": "训练凳",
    "barbell": "杠铃",
    "cable_machine": "龙门架/绳索",
    "gym_machine": "健身房固定器械",
    "cardio_machine": "有氧器械（跑步机/单车）",
}

INJURY_LABELS: dict[str, str] = {
    "none": "无伤病",
    "knee_pain": "膝关节不适/疼痛",
    "lower_back_pain": "下背/腰部不适",
    "shoulder_impingement": "肩峰撞击/肩痛",
    "wrist_pain": "手腕疼痛",
    "ankle_instability": "踝关节不稳",
    "neck_strain": "颈部劳损",
    "elbow_tendinitis": "肘部肌腱炎",
}

MEDICAL_RED_FLAG_LABELS: dict[MedicalRedFlag, str] = {
    "chest_pain_or_dizziness": "运动时胸痛、心悸或晕厥",
    "uncontrolled_hypertension": "未控制的高血压",
    "recent_surgery_or_fracture": "近期手术或骨折尚未康复",
    "pregnancy_high_risk": "高危孕期或产后未获医生许可",
    "severe_cardiopulmonary_disease": "严重心肺疾病",
}

TIMEZONE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Asia/Shanghai", "北京时间（Asia/Shanghai）"),
    ("Asia/Hong_Kong", "香港时间（Asia/Hong_Kong）"),
    ("Asia/Tokyo", "东京时间（Asia/Tokyo）"),
    ("Asia/Singapore", "新加坡时间（Asia/Singapore）"),
    ("America/Los_Angeles", "美西时间（America/Los_Angeles）"),
    ("America/New_York", "美东时间（America/New_York）"),
    ("Europe/London", "伦敦时间（Europe/London）"),
    ("UTC", "协调世界时（UTC）"),
)

_VALID_GOALS = frozenset(GOAL_LABELS.keys())
_VALID_EQUIPMENT = frozenset(EQUIPMENT_LABELS.keys())
_VALID_INJURIES = frozenset(k for k in INJURY_LABELS if k != "none")
_VALID_RED_FLAGS = frozenset(MEDICAL_RED_FLAG_LABELS.keys())

_WEEKDAY_CN: dict[int, str] = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}


def _unwrap_scalar(raw: Any) -> str:
    """容错提取单选/输入框标量值（兼容 str、数字、单元素 list 或 dict{'value': ...}）。"""
    if raw is None:
        return ""
    if isinstance(raw, list):
        return _unwrap_scalar(raw[0]) if raw else ""
    if isinstance(raw, dict):
        if "value" in raw:
            return _unwrap_scalar(raw["value"])
        return ""
    return str(raw).strip()


def _unwrap_multi(raw: Any) -> list[str]:
    """容错提取多选字段列表（兼容 list、逗号/中文逗号分隔字符串、JSON 数组字符串或单值）。"""
    if raw is None:
        return []
    if isinstance(raw, list):
        items: list[str] = []
        for elem in raw:
            val = _unwrap_scalar(elem)
            if val:
                items.append(val)
        return items
    if isinstance(raw, dict):
        val = _unwrap_scalar(raw)
        return [val] if val else []
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return _unwrap_multi(loaded)
        except json.JSONDecodeError:
            pass
    parts = [p.strip() for p in re.split(r"[,，;；]+", text) if p.strip()]
    return parts


def parse_onboarding_form(
    form_value: dict[str, Any] | None,
) -> tuple[UserProfilePatch, list[str]]:
    """唯一建档表单解析入口：容错归一化单选/多选/数字字符串，返回 (UserProfilePatch, errors)。"""
    raw = form_value if isinstance(form_value, dict) else {}
    errors: list[str] = []
    parsed: dict[str, Any] = {}

    # 1. 性别
    gender_raw = _unwrap_scalar(raw.get("gender")).lower()
    if gender_raw in ("male", "男"):
        parsed["gender"] = "male"
    elif gender_raw in ("female", "女"):
        parsed["gender"] = "female"
    else:
        errors.append("请选择生理性别（男/女）")

    # 2. 年龄（12~100 整数）
    age_raw = _unwrap_scalar(raw.get("age"))
    try:
        age_float = float(age_raw)
        if not age_float.is_integer():
            raise ValueError("non-integer")
        age_int = int(age_float)
        if not (12 <= age_int <= 100):
            errors.append("年龄需在 12 ~ 100 岁之间")
        else:
            parsed["age"] = age_int
    except ValueError:
        errors.append("请输入有效的整数年龄（12 ~ 100）")

    # 3. 身高（100 < height_cm < 250）
    height_raw = _unwrap_scalar(raw.get("height_cm"))
    try:
        height_val = float(height_raw)
        if not (100 < height_val < 250):
            errors.append("身高需在 100 ~ 250 cm 之间")
        else:
            parsed["height_cm"] = round(height_val, 1)
    except ValueError:
        errors.append("请输入有效的身高数值（cm）")

    # 4. 体重（25 < weight_kg < 300）
    weight_raw = _unwrap_scalar(raw.get("weight_kg"))
    try:
        weight_val = float(weight_raw)
        if not (25 < weight_val < 300):
            errors.append("体重需在 25 ~ 300 kg 之间")
        else:
            parsed["weight_kg"] = round(weight_val, 1)
    except ValueError:
        errors.append("请输入有效的体重数值（kg）")

    # 5. 核心目标
    goal_raw = _unwrap_scalar(raw.get("goal"))
    if goal_raw in _VALID_GOALS:
        parsed["goal"] = cast(GoalType, goal_raw)
    else:
        errors.append("请选择核心训练目标")

    # 6. 每周训练天数（1~7）
    days_raw = _unwrap_scalar(raw.get("days_per_week"))
    try:
        days_float = float(days_raw)
        if not days_float.is_integer():
            raise ValueError("non-integer")
        days_int = int(days_float)
        if not (1 <= days_int <= 7):
            errors.append("每周训练天数需在 1 ~ 7 天之间")
        else:
            parsed["days_per_week"] = days_int
    except ValueError:
        errors.append("请选择每周可训练天数（1 ~ 7 天）")

    # 7. 可用器材（多选，至少 1 项）
    equip_list = _unwrap_multi(raw.get("equipment"))
    valid_equip: list[EquipmentTag] = []
    invalid_equip: list[str] = []
    for item in equip_list:
        if item in _VALID_EQUIPMENT:
            tag = cast(EquipmentTag, item)
            if tag not in valid_equip:
                valid_equip.append(tag)
        else:
            invalid_equip.append(item)
    if invalid_equip:
        errors.append(f"包含无法识别的器材选项：{', '.join(invalid_equip)}")
    elif not valid_equip:
        errors.append("请至少选择一项可用器材（纯徒手请选择「徒手（无器械）」）")
    else:
        parsed["equipment"] = valid_equip

    # 8. 伤病情况（多选，含「无」映射为 []）
    injury_list = _unwrap_multi(raw.get("injuries"))
    valid_injuries: list[InjuryTag] = []
    invalid_injuries: list[str] = []
    for item in injury_list:
        if item.lower() in ("none", "无", "无伤病"):
            continue
        if item in _VALID_INJURIES:
            tag = cast(InjuryTag, item)
            if tag not in valid_injuries:
                valid_injuries.append(tag)
        else:
            invalid_injuries.append(item)
    if invalid_injuries:
        errors.append(f"包含无法识别的伤病选项：{', '.join(invalid_injuries)}")
    else:
        parsed["injuries"] = valid_injuries

    # 9. 时区（默认 Asia/Shanghai）
    tz_raw = _unwrap_scalar(raw.get("timezone")) or "Asia/Shanghai"
    try:
        ZoneInfo(tz_raw)
        parsed["timezone"] = tz_raw
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        errors.append(f"不支持的时区标识：{tz_raw}")

    return UserProfilePatch.model_validate(parsed), errors


def parse_parq_form(
    form_value: dict[str, Any] | None,
) -> tuple[list[MedicalRedFlag], list[str]]:
    """解析 PAR-Q 安全筛查多选表单（容错处理 list / 逗号字符串 / 空值）。"""
    raw = form_value if isinstance(form_value, dict) else {}
    raw_flags = _unwrap_multi(raw.get("medical_red_flags"))
    flags: list[MedicalRedFlag] = []
    invalid: list[str] = []
    for item in raw_flags:
        if item.lower() in ("none", "无", "无以上情况"):
            continue
        if item in _VALID_RED_FLAGS:
            tag = cast(MedicalRedFlag, item)
            if tag not in flags:
                flags.append(tag)
        else:
            invalid.append(item)
    errors = [f"包含无法识别的筛查项：{', '.join(invalid)}"] if invalid else []
    return flags, errors


def _select_options(items: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [
        {"text": {"tag": "plain_text", "content": label}, "value": value} for value, label in items
    ]


def build_onboarding_form_card(
    *,
    values: dict[str, Any] | None = None,
    errors: list[str] | None = None,
) -> CoachCard:
    """构建飞书 Card JSON 2.0 建档表单卡片（支持校验失败后回显已填值与错误提示）。"""
    vals = values or {}
    intro_lines = ["填写基础信息，我将在下一步为你完成安全筛查并生成专属训练与饮食计划："]
    if errors:
        err_md = "\n".join(f"- {e}" for e in errors)
        intro_lines.append(f"**请修正以下输入后重新提交：**\n{err_md}")
    markdown_body = "\n\n".join(intro_lines)

    gender_field: dict[str, Any] = {
        "tag": "select_static",
        "name": "gender",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "生理性别（必填）"},
        "options": _select_options(list(GENDER_LABELS.items())),
    }
    if vals.get("gender") in GENDER_LABELS:
        gender_field["initial_option"] = str(vals["gender"])

    age_field: dict[str, Any] = {
        "tag": "input",
        "name": "age",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "年龄（例如 28）"},
    }
    if vals.get("age") not in (None, ""):
        age_field["default_value"] = str(vals["age"])

    height_field: dict[str, Any] = {
        "tag": "input",
        "name": "height_cm",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "身高 cm（例如 175）"},
    }
    if vals.get("height_cm") not in (None, ""):
        height_field["default_value"] = str(vals["height_cm"])

    weight_field: dict[str, Any] = {
        "tag": "input",
        "name": "weight_kg",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "体重 kg（例如 72.5）"},
    }
    if vals.get("weight_kg") not in (None, ""):
        weight_field["default_value"] = str(vals["weight_kg"])

    goal_field: dict[str, Any] = {
        "tag": "select_static",
        "name": "goal",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "核心训练目标（必填）"},
        "options": _select_options(list(GOAL_LABELS.items())),
    }
    if vals.get("goal") in _VALID_GOALS:
        goal_field["initial_option"] = str(vals["goal"])

    days_field: dict[str, Any] = {
        "tag": "select_static",
        "name": "days_per_week",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "每周可训练天数（1~7）"},
        "options": _select_options([(str(d), f"每周 {d} 天") for d in range(1, 8)]),
    }
    if vals.get("days_per_week") not in (None, ""):
        days_field["initial_option"] = str(vals["days_per_week"])

    equipment_field: dict[str, Any] = {
        "tag": "multi_select_static",
        "name": "equipment",
        "required": True,
        "placeholder": {"tag": "plain_text", "content": "可用器材（可多选，纯徒手选徒手）"},
        "options": _select_options(list(EQUIPMENT_LABELS.items())),
    }
    eq_init = [v for v in _unwrap_multi(vals.get("equipment")) if v in _VALID_EQUIPMENT]
    if eq_init:
        equipment_field["initial_options"] = eq_init

    injuries_field: dict[str, Any] = {
        "tag": "multi_select_static",
        "name": "injuries",
        "placeholder": {"tag": "plain_text", "content": "伤病部位（可多选，无伤病选「无伤病」）"},
        "options": _select_options(list(INJURY_LABELS.items())),
    }
    inj_raw = vals.get("injuries")
    if isinstance(inj_raw, list) and len(inj_raw) == 0:
        injuries_field["initial_options"] = ["none"]
    else:
        inj_init = [v for v in _unwrap_multi(inj_raw) if v in INJURY_LABELS]
        if inj_init:
            injuries_field["initial_options"] = inj_init

    tz_val = _unwrap_scalar(vals.get("timezone")) or "Asia/Shanghai"
    tz_options = list(TIMEZONE_OPTIONS)
    if all(opt[0] != tz_val for opt in tz_options):
        tz_options.append((tz_val, tz_val))
    timezone_field: dict[str, Any] = {
        "tag": "select_static",
        "name": "timezone",
        "initial_option": tz_val,
        "placeholder": {"tag": "plain_text", "content": "所在时区"},
        "options": _select_options(tz_options),
    }

    submit_button: dict[str, Any] = {
        "tag": "button",
        "name": "onboarding_submit_profile",
        "text": {"tag": "plain_text", "content": "下一步：安全筛查"},
        "type": "primary",
        "form_action_type": "submit",
        "value": {"action_id": "onboarding_submit_profile"},
    }

    body_elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": markdown_body},
        {
            "tag": "form",
            "name": "onboarding_profile_form",
            "elements": [
                gender_field,
                age_field,
                height_field,
                weight_field,
                goal_field,
                days_field,
                equipment_field,
                injuries_field,
                timezone_field,
                submit_button,
            ],
        },
    ]
    return CoachCard(
        title="开启专属教练档案" if not errors else "请补充或修正建档信息",
        theme="orange" if errors else "blue",
        markdown_body=markdown_body,
        body_elements=body_elements,
    )


def build_parq_card(*, errors: list[str] | None = None) -> CoachCard:
    """构建 PAR-Q+ 医疗安全筛查表单卡片。"""
    lines = [
        "在生成任何运动与饮食处方前，请如实确认是否存在以下 **PAR-Q+ 医疗高危情况**：",
        (
            "- 若存在任一项，请在下方下拉框中勾选"
            "（系统将为你提供安全的医学转诊建议，不会盲目开具训练计划）；"
        ),
        "- 若**全部均无**，直接保持留空并点击「以上如实填写，确认提交」即可开始生成计划。",
    ]
    if errors:
        lines.append("**提交校验未通过：**\n" + "\n".join(f"- {e}" for e in errors))
    markdown_body = "\n\n".join(lines)

    body_elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": markdown_body},
        {
            "tag": "form",
            "name": "onboarding_parq_form",
            "elements": [
                {
                    "tag": "multi_select_static",
                    "name": "medical_red_flags",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "如存在高危情况请勾选（无高危项请留空）",
                    },
                    "options": _select_options(list(MEDICAL_RED_FLAG_LABELS.items())),
                },
                {
                    "tag": "button",
                    "name": "onboarding_submit_parq",
                    "text": {"tag": "plain_text", "content": "以上如实填写，确认提交"},
                    "type": "primary",
                    "form_action_type": "submit",
                    "value": {"action_id": "onboarding_submit_parq"},
                },
            ],
        },
    ]
    return CoachCard(
        title="PAR-Q+ 运动安全筛查",
        theme="orange" if errors else "blue",
        markdown_body=markdown_body,
        body_elements=body_elements,
    )


def build_plan_progress_card(
    current_stage: str,
    *,
    completed_stages: list[str] | None = None,
    note: str | None = None,
) -> CoachCard:
    """构建方案生成阶段进度卡片（原地 Patch 更新，≥1 秒节流）。"""
    lines = [f"**当前阶段：**{current_stage}"]
    if completed_stages:
        lines.append("**已完成：**" + " → ".join(completed_stages))
    if note:
        lines.append(note)
    return CoachCard(
        title="正在生成专属训练与饮食方案",
        theme="blue",
        markdown_body="\n\n".join(lines),
    )


def build_plan_preview_card(
    *,
    workout_plan: WorkoutPlan | None,
    diet_plan: DietPlan | None,
    policy_warnings: list[str] | None = None,
    is_fallback: bool = False,
    revision_round: int = 0,
    allow_revise: bool = True,
    extra_notice: str | None = None,
) -> CoachCard:
    """构建 HITL 方案预览卡片（按钮仅携带 action_id，不含 thread_id）。"""
    sections: list[str] = []
    if is_fallback:
        sections.append(
            "⚠️ **安全兜底方案提示**：模型多次审核未通过，已自动切换为确定性运动科学安全模板。"
        )
    if revision_round > 0:
        sections.append(f"🔄 **第 {revision_round} 轮调整后的新版方案预览**")

    if workout_plan is not None:
        w_lines = [f"**每周训练安排（共 {len(workout_plan.weekly_schedule)} 天）**"]
        if workout_plan.summary:
            w_lines.append(workout_plan.summary)
        for day in workout_plan.weekly_schedule:
            weekday = _WEEKDAY_CN.get(day.day_index, f"Day {day.day_index}")
            ex_names = "、".join(ex.name for ex in day.exercises[:4])
            if len(day.exercises) > 4:
                ex_names += f" 等 {len(day.exercises)} 项"
            w_lines.append(f"- **{weekday} · {day.focus}**：{ex_names}")
        sections.append("\n".join(w_lines))

    if diet_plan is not None:
        sections.append(
            "**每日营养目标**\n"
            f"- 热量：**{diet_plan.target_calories:.0f} kcal**"
            f"（方案精算 {diet_plan.actual_calories:.0f} kcal）\n"
            f"- 三大营养素：蛋白 **{diet_plan.protein_g:.0f}g** / "
            f"碳水 **{diet_plan.carbs_g:.0f}g** / 脂肪 **{diet_plan.fat_g:.0f}g**"
        )

    if policy_warnings:
        warn_md = "\n".join(f"- {w}" for w in policy_warnings)
        sections.append(f"**安全与策略提醒**\n{warn_md}")

    if extra_notice:
        sections.append(extra_notice)

    actions: list[QuickAction] = [
        QuickAction(
            label="确认生效",
            action_id="plan_approve",
            style="primary",
            payload={},
        )
    ]
    if allow_revise:
        actions.append(
            QuickAction(
                label="我要调整",
                action_id="plan_revise",
                style="default",
                payload={},
            )
        )

    return CoachCard(
        title="专属训练与饮食方案预览（安全兜底）" if is_fallback else "专属训练与饮食方案预览",
        theme="orange" if is_fallback else "blue",
        markdown_body="\n\n".join(sections) or "方案已生成，请确认是否生效。",
        actions=actions,
    )


def build_plan_approved_card(plan_version: int) -> CoachCard:
    """构建方案确认生效后的收口卡片（无按钮）。"""
    body = (
        f"方案已正式生效（当前版本 **v{plan_version}**）！\n\n"
        "**接下来你可以直接在这里：**\n"
        "- 发送餐食照片或营养成分表：自动识别热量并追踪每日剩余预算；\n"
        "- 发送 `#telemetry sleep=7.5 hrv=55 rhr=58` 或点底部菜单查看今日课表；\n"
        "- 随时告诉我饮食禁忌或体感疲劳，我会动态帮你微调。"
    )
    return CoachCard(
        title="方案已生效",
        theme="green",
        markdown_body=body,
    )


def build_plan_failed_card(detail: str = "") -> CoachCard:
    """构建方案生成失败卡片（橙色 + 重试按钮）。"""
    body = "生成失败，请稍后重试。"
    if detail:
        body += f"\n\n原因参考：{detail}"
    return CoachCard(
        title="方案生成暂未完成",
        theme="orange",
        markdown_body=body,
        actions=[
            QuickAction(
                label="重试",
                action_id="plan_retry",
                style="primary",
                payload={},
            )
        ],
    )


def build_today_workout_card(
    workout_plan: WorkoutPlan,
    *,
    day_index: int,
    local_date_str: str,
    today_session: DailyWorkout | None = None,
    use_explicit_session: bool = False,
) -> CoachCard:
    """构建「今日课表」卡片（支持直接传入按日解析后的生效课表）。"""
    weekday = _WEEKDAY_CN.get(day_index, f"Day {day_index}")
    if not use_explicit_session and today_session is None:
        today_session = next(
            (day for day in workout_plan.weekly_schedule if day.day_index == day_index),
            None,
        )
    if today_session is None:
        upcoming = "、".join(
            _WEEKDAY_CN.get(day.day_index, f"Day {day.day_index}")
            for day in workout_plan.weekly_schedule
        )
        return CoachCard(
            title=f"今日课表 · {weekday}（主动休息日）",
            theme="green",
            markdown_body=(
                f"今天（{local_date_str} {weekday}）是计划中的**休息恢复日**。\n\n"
                "建议轻松散步 6000~8000 步或拉伸放松，保证蛋白质达标与充足睡眠。\n"
                f"本周训练日安排：{upcoming}"
            ),
        )

    ex_lines = []
    for idx, ex in enumerate(today_session.exercises, start=1):
        if ex.duration_seconds:
            spec = f"{ex.sets} 组 × {ex.duration_seconds} 秒"
        else:
            spec = f"{ex.sets} 组 × {ex.reps_min}~{ex.reps_max} 次"
        ex_lines.append(f"{idx}. **{ex.name}** — {spec}（组休 {ex.rest_seconds}s）")
    body = (
        f"**{local_date_str} {weekday} · {today_session.focus}**\n\n"
        + "\n".join(ex_lines)
        + "\n\n若今天体感疲惫或酸痛，直接告诉我「今天有点累」即可动态降载。"
    )
    return CoachCard(
        title=f"今日课表 · {today_session.focus}",
        theme="blue",
        markdown_body=body,
    )


def build_meal_guide_card() -> CoachCard:
    """构建菜单「记一餐」指引卡片。"""
    return CoachCard(
        title="怎么快速记一餐？",
        theme="blue",
        markdown_body=(
            "你可以任选以下方式直接发在这个窗口里：\n"
            "- **直接发餐食照片**：我会自动识别食材克重、中式烹饪吸油与热量，并给你确认按钮；\n"
            "- **拍预包装营养成分表**：自动完成 kJ → kcal 精确换算；\n"
            "- **查剩余预算**：直接发送「今天还能吃多少」。"
        ),
    )


def build_menu_placeholder_card(title: str, milestone: str, description: str) -> CoachCard:
    """构建 M2/M4 预留菜单项的「即将开放」说明卡片。"""
    return CoachCard(
        title=f"{title}（即将开放）",
        theme="blue",
        markdown_body=f"{description}\n\n该能力计划在 **{milestone}** 里程碑上线，敬请期待。",
    )


def is_explicit_rebuild_text(text: str) -> bool:
    """判断已有计划用户是否表达明确的重建/重新建档意图（避免「开始」子串误伤快路）。"""
    stripped = text.strip()
    if not stripped:
        return False
    if stripped == "重新生成":
        return True
    explicit_phrases: tuple[str, ...] = (
        "重新生成计划",
        "重新建档",
        "重新制定计划",
    )
    return any(phrase in stripped for phrase in explicit_phrases)
