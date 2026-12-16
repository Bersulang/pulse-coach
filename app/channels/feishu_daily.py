import json
from datetime import date
from typing import Any

from app.channels.base import CoachCard, QuickAction
from app.schemas.fitness import DailyWorkout, MuscleGroup
from app.schemas.telemetry import BiometricInput

MAX_MORNING_NOTES_LEN = 200

SLEEP_BUCKET_HOURS: dict[str, float] = {
    "<5": 4.5,
    "5-6": 5.5,
    "6-7": 6.5,
    "7-8": 7.5,
    "8+": 8.5,
}

_SLEEP_BUCKET_SCORE: dict[str, int] = {
    "<5": 1,
    "5-6": 2,
    "6-7": 3,
    "7-8": 4,
    "8+": 5,
}

SLEEP_BUCKET_OPTIONS: list[tuple[str, str]] = [
    ("<5", "不足 5 小时"),
    ("5-6", "5 ~ 6 小时"),
    ("6-7", "6 ~ 7 小时"),
    ("7-8", "7 ~ 8 小时"),
    ("8+", "8 小时以上"),
]

ENERGY_OPTIONS: list[tuple[str, str]] = [
    ("1", "1 分（很疲惫）"),
    ("2", "2 分（偏累）"),
    ("3", "3 分（一般）"),
    ("4", "4 分（良好）"),
    ("5", "5 分（精力充沛）"),
]

DISCOMFORT_LABELS: dict[str, str] = {
    "none": "无明显不适",
    "knee": "膝盖不适",
    "lower_back": "腰背酸痛",
    "shoulder": "肩部不适",
    "full_body_sore": "全身酸痛",
}

RPE_OPTIONS: list[tuple[str, str]] = [
    ("1", "RPE 1（几乎无感）"),
    ("2", "RPE 2（非常轻松）"),
    ("3", "RPE 3（轻松热身）"),
    ("4", "RPE 4（较轻松）"),
    ("5", "RPE 5（中等偏轻）"),
    ("6", "RPE 6（中等强度）"),
    ("7", "RPE 7（有挑战，余力 3 次）"),
    ("8", "RPE 8（较吃力，余力 2 次）"),
    ("9", "RPE 9（接近力竭，余力 1 次）"),
    ("10", "RPE 10（完全力竭）"),
]


def _select_options(items: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [
        {"text": {"tag": "plain_text", "content": label}, "value": value} for value, label in items
    ]


def _extract_scalar(value: Any) -> str:
    """宽容提取飞书表单单选/输入值（兼容 str、int/float、单元素 list 与 {value: ...}）。"""
    if value is None:
        return ""
    if isinstance(value, dict):
        inner = value.get("value")
        return "" if inner is None else str(inner).strip()
    if isinstance(value, list):
        if not value:
            return ""
        return _extract_scalar(value[0])
    return str(value).strip()


def _extract_list(value: Any) -> list[str]:
    """宽容提取飞书表单多选值（兼容 list、JSON 数组串、逗号分隔串与 dict 项）。"""
    if value is None:
        return []
    if isinstance(value, list):
        raw_items = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                decoded = json.loads(stripped)
                raw_items = decoded if isinstance(decoded, list) else [stripped]
            except json.JSONDecodeError:
                raw_items = [s.strip() for s in stripped.split(",") if s.strip()]
        else:
            raw_items = [s.strip() for s in stripped.split(",") if s.strip()]
    elif isinstance(value, dict):
        raw_items = [value]
    else:
        raw_items = [value]

    out: list[str] = []
    for item in raw_items:
        s = _extract_scalar(item)
        if s and s not in out:
            out.append(s)
    return out


def format_daily_workout_summary(day: DailyWorkout | None) -> str:
    """将单日生效课表格式化为精简可读的 Markdown 清单。"""
    if day is None:
        return "**今日课表：休息恢复日**"
    lines = [f"**今日课表 · {day.focus}**"]
    for idx, ex in enumerate(day.exercises, start=1):
        if ex.duration_seconds:
            spec = f"{ex.sets} 组 × {ex.duration_seconds} 秒"
        else:
            spec = f"{ex.sets} 组 × {ex.reps_min}~{ex.reps_max} 次"
        lines.append(f"{idx}. **{ex.name}** — {spec}（组休 {ex.rest_seconds}s）")
    return "\n".join(lines)


def parse_morning_checkin_form(
    form_value: dict[str, Any] | None,
    *,
    local_date: date | None = None,
) -> tuple[BiometricInput | None, list[str]]:
    """纯函数：宽容解析晨间主动问候表单并转换为 BiometricInput（source='manual_checkin'）。"""
    raw = form_value if isinstance(form_value, dict) else {}
    errors: list[str] = []

    sleep_bucket = _extract_scalar(raw.get("sleep_bucket"))
    if sleep_bucket not in SLEEP_BUCKET_HOURS:
        errors.append("请选择昨晚睡眠时长")

    energy_str = _extract_scalar(raw.get("subjective_energy"))
    energy_val: int | None = None
    if not energy_str:
        errors.append("请选择今日精力评分（1~5）")
    else:
        try:
            parsed_energy = int(float(energy_str))
            if 1 <= parsed_energy <= 5:
                energy_val = parsed_energy
            else:
                errors.append("今日精力评分必须在 1 到 5 之间")
        except ValueError:
            errors.append("今日精力评分格式不正确")

    discomfort_items = _extract_list(raw.get("discomfort"))
    unknown_discomfort = [item for item in discomfort_items if item not in DISCOMFORT_LABELS]
    if unknown_discomfort:
        errors.append(f"存在无法识别的不适部位选项：{', '.join(unknown_discomfort)}")

    notes = _extract_scalar(raw.get("notes"))
    if len(notes) > MAX_MORNING_NOTES_LEN:
        errors.append(f"补充备注请控制在 {MAX_MORNING_NOTES_LEN} 字以内")

    if errors:
        return None, errors

    active_discomfort = [item for item in discomfort_items if item != "none"]
    complaint_parts = [DISCOMFORT_LABELS[item] for item in active_discomfort]
    if notes:
        complaint_parts.append(notes)
    complaint_text = "；".join(complaint_parts)

    doms: dict[MuscleGroup, int] = {}
    if "full_body_sore" in active_discomfort:
        doms = {"quads": 3, "chest": 3, "back": 3}

    bio = BiometricInput(
        source="manual_checkin",
        local_date=local_date,
        sleep_hours=SLEEP_BUCKET_HOURS[sleep_bucket],
        subjective_sleep_score=_SLEEP_BUCKET_SCORE[sleep_bucket],
        subjective_energy=energy_val,
        doms=doms,
        complaint_text=complaint_text,
    )
    return bio, []


def build_morning_checkin_card(
    *,
    local_date_str: str | None = None,
    today_focus: str | None = None,
    values: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    reschedule_original_time: str | None = None,
    reschedule_candidates: list[str] | tuple[str, ...] | None = None,
) -> CoachCard:
    """构建晨间主动问候体征表单卡片（Card JSON 2.0 form 容器，可选附日历冲突改期按钮）。"""
    vals = values or {}
    lines = ["早安！今天有训练安排，花 10 秒告诉我昨晚恢复情况，我来帮你确认今天是照常练还是微调："]
    if today_focus:
        lines.append(f"**今日计划重点：**{today_focus}")
    candidates = [str(c).strip() for c in (reschedule_candidates or ()) if str(c).strip()][:2]
    if reschedule_original_time and candidates:
        cand_text = " 或 ".join(candidates)
        lines.append(
            f"⏰ 今天 **{reschedule_original_time}** 与你的日程冲突，改到 **{cand_text}**？"
        )
    if errors:
        lines.append("**提交校验未通过，请检查：**\n" + "\n".join(f"- {e}" for e in errors))
    markdown_body = "\n\n".join(lines)

    sleep_el: dict[str, Any] = {
        "tag": "select_static",
        "name": "sleep_bucket",
        "placeholder": {"tag": "plain_text", "content": "昨晚睡眠时长（必填）"},
        "options": _select_options(SLEEP_BUCKET_OPTIONS),
    }
    init_sleep = _extract_scalar(vals.get("sleep_bucket"))
    if init_sleep in SLEEP_BUCKET_HOURS:
        sleep_el["initial_option"] = init_sleep

    energy_el: dict[str, Any] = {
        "tag": "select_static",
        "name": "subjective_energy",
        "placeholder": {"tag": "plain_text", "content": "今日精力评分 1~5（必填）"},
        "options": _select_options(ENERGY_OPTIONS),
    }
    init_energy = _extract_scalar(vals.get("subjective_energy"))
    if init_energy in {"1", "2", "3", "4", "5"}:
        energy_el["initial_option"] = init_energy

    discomfort_el: dict[str, Any] = {
        "tag": "multi_select_static",
        "name": "discomfort",
        "placeholder": {
            "tag": "plain_text",
            "content": "身体不适部位（可多选，无不适可选无或留空）",
        },
        "options": _select_options(list(DISCOMFORT_LABELS.items())),
    }
    init_discomfort = [d for d in _extract_list(vals.get("discomfort")) if d in DISCOMFORT_LABELS]
    if init_discomfort:
        discomfort_el["selected_values"] = init_discomfort

    notes_el: dict[str, Any] = {
        "tag": "input",
        "name": "notes",
        "placeholder": {
            "tag": "plain_text",
            "content": "可选备注（如昨晚熬夜、某部位酸痛，≤200字）",
        },
    }
    init_notes = _extract_scalar(vals.get("notes"))
    if init_notes:
        notes_el["default_value"] = init_notes

    submit_value: dict[str, Any] = {"action_id": "morning_checkin_submit"}
    if local_date_str:
        submit_value["local_date"] = local_date_str

    body_elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": markdown_body},
        {
            "tag": "form",
            "name": "morning_checkin_form",
            "elements": [
                sleep_el,
                energy_el,
                discomfort_el,
                notes_el,
                {
                    "tag": "button",
                    "name": "morning_checkin_submit",
                    "text": {"tag": "plain_text", "content": "提交并评估今日状态"},
                    "type": "primary",
                    "form_action_type": "submit",
                    "value": submit_value,
                },
            ],
        },
    ]
    if reschedule_original_time and candidates:
        for idx, cand_time in enumerate(candidates):
            body_elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"改到 {cand_time}"},
                    "type": "default",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "action_id": "reschedule_today",
                                "candidate_idx": idx,
                            },
                        }
                    ],
                }
            )
    return CoachCard(
        title="早安状态签到 · 10 秒快速评估",
        theme="orange" if errors else "blue",
        markdown_body=markdown_body,
        body_elements=body_elements,
    )


def append_reschedule_to_readiness_card(
    card: CoachCard,
    *,
    original_time: str,
    candidates: tuple[str, ...] | list[str],
) -> CoachCard:
    """在准备度结果卡片中追加日历忙闲冲突提示与 ≤2 个候选改期按钮（value 仅带序号）。"""
    valid_cands = [str(c).strip() for c in candidates if str(c).strip()][:2]
    if not valid_cands:
        return card
    cand_text = " 或 ".join(valid_cands)
    notice = f"⏰ 今天 **{original_time}** 与日程冲突，改到 **{cand_text}**？"
    extra_actions = [
        QuickAction(
            label=f"改到 {cand_time}",
            action_id="reschedule_today",
            style="default",
            payload={"candidate_idx": idx},
        )
        for idx, cand_time in enumerate(valid_cands)
    ]
    return CoachCard(
        title=card.title,
        theme=card.theme,
        markdown_body=f"{card.markdown_body}\n\n{notice}",
        actions=[*card.actions, *extra_actions],
        body_elements=card.body_elements,
    )


def build_voice_guidance_card(reason: str | None = None) -> CoachCard:
    """构建未配置 ASR 或语音转写失败时的友好指引卡片（零异常打断）。"""
    lines: list[str] = []
    if reason:
        lines.append(reason)
    lines.append(
        "你可以在飞书里**长按语音按钮，选择「转文字发送」**；"
        "或者联系部署者配置语音识别环境变量（`ASR_API_KEY` / `ASR_BASE_URL` / `ASR_MODEL`）。"
    )
    return CoachCard(
        title="语音暂无法自动转写",
        theme="blue",
        markdown_body="\n\n".join(lines),
    )


def parse_evening_rpe_form(form_value: dict[str, Any] | None) -> tuple[int | None, list[str]]:
    """纯函数：宽容解析晚间打卡表单中的 RPE 评分（1..10）。"""
    raw = form_value if isinstance(form_value, dict) else {}
    rpe_str = _extract_scalar(raw.get("rpe_score"))
    if not rpe_str:
        return None, ["请选择今日训练 RPE 评分（1~10）"]
    try:
        rpe_val = int(float(rpe_str))
    except ValueError:
        return None, ["RPE 评分格式不正确，请选择 1~10"]
    if not 1 <= rpe_val <= 10:
        return None, ["RPE 评分必须在 1 到 10 之间"]
    return rpe_val, []


def build_evening_check_card(
    *,
    need_workout_checkin: bool,
    diet_summary: str | None,
    today_focus: str | None,
    local_date_str: str,
    rpe_only_checkin: bool = False,
    errors: list[str] | None = None,
) -> CoachCard:
    """构建晚间合并卡片：支持完整训练打卡、仅补填 RPE（表格已有组次）与饮食小结。"""
    sections: list[str] = []
    if need_workout_checkin:
        focus_part = f"（今日计划：**{today_focus}**）" if today_focus else ""
        sections.append(f"晚上好！今天练了吗{focus_part}？选一个 RPE 即可一键完成今日打卡。")
    elif rpe_only_checkin:
        sections.append(
            "晚上好！已从训练本同步你今天填写的动作组次，补选一个整体主观体感 RPE（1~10），"
            "帮助我更准确地评估下周进阶。"
        )
    else:
        sections.append("晚上好！这是你今天的饮食能量小结：")

    if diet_summary:
        sections.append(diet_summary)

    if errors:
        sections.append("**打卡未完成：**\n" + "\n".join(f"- {e}" for e in errors))

    markdown_body = "\n\n".join(sections)

    if not need_workout_checkin and not rpe_only_checkin:
        return CoachCard(
            title="晚间小结 · 今日营养回顾",
            theme="blue",
            markdown_body=markdown_body,
        )

    submit_label = "练完了" if need_workout_checkin else "提交 RPE"
    body_elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": markdown_body},
        {
            "tag": "form",
            "name": "evening_workout_form",
            "elements": [
                {
                    "tag": "select_static",
                    "name": "rpe_score",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": f"选择今日训练体感 RPE（1~10，点「{submit_label}」必填）",
                    },
                    "options": _select_options(RPE_OPTIONS),
                },
                {
                    "tag": "button",
                    "name": "evening_workout_done",
                    "text": {"tag": "plain_text", "content": submit_label},
                    "type": "primary",
                    "form_action_type": "submit",
                    "value": {
                        "action_id": "evening_workout_done",
                        "local_date": local_date_str,
                        "rpe_only": rpe_only_checkin and not need_workout_checkin,
                    },
                },
            ],
        },
    ]
    if need_workout_checkin:
        body_elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "今天没练"},
                "type": "default",
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "action_id": "evening_workout_skipped",
                            "local_date": local_date_str,
                        },
                    }
                ],
            }
        )
    card_title = "晚间打卡 · 今天练了吗" if need_workout_checkin else "晚间补充 · 记录今日训练 RPE"
    return CoachCard(
        title=card_title,
        theme="orange" if errors else "blue",
        markdown_body=markdown_body,
        body_elements=body_elements,
    )


_PROGRESSION_ACTION_LABELS: dict[str, str] = {
    "progress": "双渐进超负荷（进阶）",
    "deload": "下周安排 Deload 减载周",
    "diet_break": "插入 1 周 Diet Break（需要手动执行）",
    "maintain": "维持现有负荷与节奏",
}


def build_weekly_review_card(review: dict[str, Any]) -> CoachCard:
    """构建周日复盘卡片：完成情况 + EMA 体重趋势 + 精记率门控 + 下周建议（按需附采纳/暂不）。"""
    eval_date = str(review.get("evaluated_date") or "").strip()
    completed = int(review.get("completed_sessions") or 0)
    skipped = int(review.get("skipped_sessions") or 0)
    avg_rpe = review.get("avg_rpe")
    rpe_text = f"{float(avg_rpe):.1f}" if avg_rpe is not None else "暂无"

    valid_weight_days = int(review.get("valid_weight_days") or 0)
    weekly_delta = review.get("weekly_weight_delta_kg")
    if weekly_delta is not None:
        weight_trend = (
            f"EMA 周变化 **{float(weekly_delta):+.2f} kg/周**"
            f"（近 7 天有效称重 {valid_weight_days} 天）"
        )
    else:
        weight_trend = f"数据不足，暂无法计算周趋势（近 7 天有效称重 {valid_weight_days} 天）"

    history_days = int(review.get("history_days") or 0)
    fine_diet_rate = float(review.get("fine_diet_rate") or 0.0)
    tdee_adjusted = bool(review.get("tdee_adjusted", False))
    prev_tdee = review.get("previous_tdee_target")
    new_tdee = review.get("new_tdee_target")
    tdee_reason = str(review.get("tdee_reason") or "").strip()

    action = str(review.get("progression_action") or "maintain")
    action_label = _PROGRESSION_ACTION_LABELS.get(action, action)
    progression_summary = str(review.get("progression_summary") or "").strip()

    actionable = bool(tdee_adjusted or action != "maintain")

    sections: list[str] = []
    if eval_date:
        sections.append(f"**复盘周期截止：**{eval_date}")

    sections.append(
        "**1. 本周完成情况**\n"
        f"- 有效训练：**{completed} 次**｜跳过：**{skipped} 次**｜平均 RPE：**{rpe_text}**"
    )
    sections.append(f"**2. 体重趋势（EMA）**\n- {weight_trend}")
    sections.append(
        "**3. 精记率与热量门控**\n"
        f"- 建档运行：**{history_days} 天**｜近 7 天精细记餐率：**{fine_diet_rate:.0%}**\n"
        f"- {tdee_reason or '本周维持原每日热量目标。'}"
    )

    advice_lines = [
        "**4. 下周建议**",
        f"- **训练决策**：{action_label}",
    ]
    if progression_summary:
        advice_lines.append(f"- {progression_summary}")

    if action == "diet_break":
        target_hint = (
            f"（参考维持热量约 **{float(new_tdee):.0f} kcal**）" if new_tdee is not None else ""
        )
        advice_lines.append(
            f"- **热量执行提示**：Diet Break **需要手动执行**{target_hint}，"
            "点击「采纳」仅作确认记录，系统不会自动修改你的每日热量目标。"
        )
    elif tdee_adjusted and prev_tdee is not None and new_tdee is not None:
        advice_lines.append(
            f"- **热量目标调整**：{float(prev_tdee):.0f} → **{float(new_tdee):.0f} kcal**"
        )
    else:
        advice_lines.append("- **热量目标**：维持当前每日热量目标不变。")

    sections.append("\n".join(advice_lines))

    actions: list[QuickAction] = []
    if actionable:
        actions = [
            QuickAction(
                label="采纳",
                action_id="weekly_adopt",
                style="primary",
                payload={},
            ),
            QuickAction(
                label="暂不",
                action_id="weekly_dismiss",
                style="default",
                payload={},
            ),
        ]

    if action in ("deload", "diet_break"):
        theme = "orange"
    elif actionable:
        theme = "green"
    else:
        theme = "blue"

    return CoachCard(
        title="周日复盘 · 训练与营养评估",
        theme=theme,
        markdown_body="\n\n".join(sections),
        actions=actions,
    )
