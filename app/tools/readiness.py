import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.schemas.fitness import DailyWorkout, ExerciseItem, WorkoutPlan
from app.schemas.telemetry import (
    BiometricInput,
    OverrideMode,
    ReadinessAssessment,
    ReadinessLevel,
    ReadinessZone,
)

MIN_WEARABLE_BASELINE_DAYS = 7
GREEN_THRESHOLD = 75
YELLOW_THRESHOLD = 50
READINESS_DEBOUNCE_DELTA = 8

_BASELINE_WINDOW_DAYS = 14
_DEFAULT_BASELINE_SLEEP_HOURS = 7.5
_MIN_SLEEP_FLOOR_HOURS = 4.5
_YELLOW_COACH_NOTE = "【黄灯降载】锁死 RPE ≤ 7，优先控制动作质量。"

_FATIGUE_KEYWORDS = re.compile(
    r"累|疲劳|没睡好|酸痛|乏力|虚弱|扛不住|头沉|困倦|tired|sore|exhausted|fatigued|drained",
    re.IGNORECASE,
)


def _get_field(item: Any, key: str, default: Any = None) -> Any:
    """兼容 ORM 对象、Pydantic 模型与 dict 的字段读取。"""
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        numeric = float(value)
        return None if math.isnan(numeric) else numeric
    return None


def _to_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _score_to_zone(score: int) -> ReadinessZone:
    if score >= GREEN_THRESHOLD:
        return "green"
    if score >= YELLOW_THRESHOLD:
        return "yellow"
    return "red"


def _score_sleep_hours(sleep_hours: float, baseline_sleep: float) -> float:
    """按个人基线睡眠时长线性评分（>=基线 100 分，<=4.5h 降为 20 分）。"""
    if sleep_hours >= baseline_sleep:
        return 100.0
    if sleep_hours <= _MIN_SLEEP_FLOOR_HOURS:
        return 20.0
    span = max(baseline_sleep - _MIN_SLEEP_FLOOR_HOURS, 1.0)
    return 20.0 + 80.0 * (sleep_hours - _MIN_SLEEP_FLOOR_HOURS) / span


def _extract_wearable_baseline(
    history_logs: Sequence[Any],
    *,
    exclude_date: date | None,
) -> tuple[int, float | None, float | None]:
    """提取去重后的近 14 天有效穿戴历史（排除当日），计算 HRV/RHR 个人基线。"""
    dated_records: dict[date, tuple[float | None, float | None]] = {}
    undated_records: list[tuple[float | None, float | None]] = []

    for log in history_logs:
        hrv = _to_float(_get_field(log, "hrv"))
        rhr = _to_float(_get_field(log, "rhr"))
        if hrv is None and rhr is None:
            continue

        log_date = _to_date(_get_field(log, "local_date"))
        if exclude_date is not None and log_date == exclude_date:
            continue

        if log_date is None:
            undated_records.append((hrv, rhr))
            continue

        prev_hrv, prev_rhr = dated_records.get(log_date, (None, None))
        dated_records[log_date] = (
            hrv if hrv is not None else prev_hrv,
            rhr if rhr is not None else prev_rhr,
        )

    ordered_records = [dated_records[d] for d in sorted(dated_records)]
    all_records = (undated_records + ordered_records)[-_BASELINE_WINDOW_DAYS:]
    wearable_days_used = len(all_records)

    hrv_values = [h for h, _ in all_records if h is not None]
    rhr_values = [r for _, r in all_records if r is not None]
    hrv_baseline = round(sum(hrv_values) / len(hrv_values), 1) if hrv_values else None
    rhr_baseline = round(sum(rhr_values) / len(rhr_values), 1) if rhr_values else None

    return wearable_days_used, hrv_baseline, rhr_baseline


def _score_prev_rpe(prev_workout_rpe: int | None) -> float:
    if prev_workout_rpe is None:
        return 80.0
    if prev_workout_rpe <= 7:
        return 90.0
    if prev_workout_rpe == 8:
        return 75.0
    if prev_workout_rpe == 9:
        return 55.0
    return 35.0


def _score_wearable_deviation(
    today_input: BiometricInput,
    *,
    hrv_baseline: float | None,
    rhr_baseline: float | None,
) -> float:
    """Level A 穿戴偏离分：基线 80 分，HRV ±10% 对应 ±18 分，RHR ±5 bpm 对应 ∓15 分。"""
    sub_scores: list[float] = []
    if today_input.hrv is not None and hrv_baseline is not None and hrv_baseline > 0:
        hrv_pct_delta = (today_input.hrv - hrv_baseline) / hrv_baseline
        sub_scores.append(_clamp(80.0 + (hrv_pct_delta / 0.10) * 18.0))

    if today_input.rhr is not None and rhr_baseline is not None:
        rhr_delta = float(today_input.rhr) - rhr_baseline
        sub_scores.append(_clamp(80.0 - (rhr_delta / 5.0) * 15.0))

    if not sub_scores:
        return 80.0
    return sum(sub_scores) / len(sub_scores)


def assess_readiness(
    *,
    today_input: BiometricInput,
    history_logs: Sequence[Any],
    prev_workout_rpe: int | None = None,
    target_muscles: Sequence[str] = (),
    baseline_sleep_hours: float | None = None,
) -> ReadinessAssessment:
    """0-Token 综合恢复准备度打分（支持 Level A/B/C 降级、冷启动校准与高 DOMS 覆写）。"""
    baseline_sleep = baseline_sleep_hours or _DEFAULT_BASELINE_SLEEP_HOURS
    wearable_days_used, hrv_baseline, rhr_baseline = _extract_wearable_baseline(
        history_logs,
        exclude_date=today_input.local_date,
    )

    has_today_wearable = today_input.hrv is not None or today_input.rhr is not None
    has_complaint = bool(today_input.complaint_text.strip())
    has_subjective_signal = (
        today_input.sleep_hours is not None
        or today_input.subjective_sleep_score is not None
        or today_input.subjective_energy is not None
        or bool(today_input.doms)
        or has_complaint
        or prev_workout_rpe is not None
    )

    max_any_doms = max(today_input.doms.values(), default=0)
    has_fatigue_keyword = bool(_FATIGUE_KEYWORDS.search(today_input.complaint_text))

    level: ReadinessLevel
    baseline_calibrating = False

    if wearable_days_used >= MIN_WEARABLE_BASELINE_DAYS and has_today_wearable:
        level = "A"
        wearable_sub = _score_wearable_deviation(
            today_input,
            hrv_baseline=hrv_baseline,
            rhr_baseline=rhr_baseline,
        )
        if today_input.sleep_hours is not None:
            sleep_sub = _score_sleep_hours(today_input.sleep_hours, baseline_sleep)
        elif today_input.subjective_sleep_score is not None:
            sleep_sub = float(today_input.subjective_sleep_score * 20)
        else:
            sleep_sub = 80.0

        doms_sub = 30.0 if max_any_doms >= 4 else (65.0 if max_any_doms == 3 else 90.0)
        if today_input.subjective_energy is not None:
            recovery_sub = (doms_sub + float(today_input.subjective_energy * 20)) / 2.0
        else:
            recovery_sub = doms_sub
        if has_fatigue_keyword:
            recovery_sub = _clamp(recovery_sub - 15.0)

        raw_score = 0.50 * wearable_sub + 0.25 * sleep_sub + 0.25 * recovery_sub
        score = int(round(_clamp(raw_score)))
    elif has_today_wearable or has_subjective_signal:
        level = "B"
        baseline_calibrating = (
            has_today_wearable and wearable_days_used < MIN_WEARABLE_BASELINE_DAYS
        )
        rpe_sub = _score_prev_rpe(prev_workout_rpe)

        if today_input.subjective_sleep_score is not None:
            sleep_sub = float(today_input.subjective_sleep_score * 20)
        elif today_input.sleep_hours is not None:
            sleep_sub = _score_sleep_hours(today_input.sleep_hours, baseline_sleep)
        else:
            sleep_sub = 75.0

        energy_sub = (
            float(today_input.subjective_energy * 20)
            if today_input.subjective_energy is not None
            else 80.0
        )
        if max_any_doms >= 4:
            energy_sub -= 40.0
        elif max_any_doms == 3:
            energy_sub -= 15.0
        if has_fatigue_keyword:
            energy_sub -= 25.0
        energy_sub = _clamp(energy_sub)

        raw_score = 0.30 * rpe_sub + 0.35 * sleep_sub + 0.35 * energy_sub
        score = int(round(_clamp(raw_score)))
    else:
        level = "C"
        score = 85
        return ReadinessAssessment(
            score=score,
            zone="green",
            level=level,
            baseline_calibrating=False,
            wearable_days_used=wearable_days_used,
            hrv_baseline=hrv_baseline,
            rhr_baseline=rhr_baseline,
            summary="Level C 零输入静默评估：综合准备度 85 分（绿灯）。",
            recommended_action="未检测到异常疲劳信号，默认沿用原定训练计划。",
        )

    target_set = set(target_muscles)
    if target_set:
        max_target_doms = max(
            (val for muscle, val in today_input.doms.items() if muscle in target_set),
            default=0,
        )
    else:
        max_target_doms = max_any_doms

    doms_override = max_target_doms >= 4
    if doms_override:
        score = min(score, 45)
        zone: ReadinessZone = "red"
    else:
        zone = _score_to_zone(score)

    zone_labels: dict[ReadinessZone, str] = {
        "green": "绿灯",
        "yellow": "黄灯",
        "red": "红灯",
    }
    summary_parts = [f"Level {level} 准备度 {score} 分（{zone_labels[zone]}）"]
    if baseline_calibrating:
        summary_parts.append(
            f"穿戴个人基线校准中（{wearable_days_used}/{MIN_WEARABLE_BASELINE_DAYS} 天），"
            "已自动降级为 Level B 评估"
        )
    if doms_override:
        summary_parts.append(f"目标肌群 DOMS={max_target_doms} ≥ 4，强制触发红灯恢复保护")
    summary = "；".join(summary_parts) + "。"

    if zone == "green":
        recommended_action = "恢复状态良好，按原定计划推进训练。"
    elif zone == "yellow":
        recommended_action = "建议执行黄灯降载：训练组数缩减约 25%，并将 RPE 控制在 7 以内。"
    else:
        recommended_action = (
            "建议执行红灯主动恢复：今日置换为 20 分钟 Zone 2 轻有氧与动态拉伸，"
            "原主课顺延至本周休息日或标记 skipped_recovery 归档。"
        )

    return ReadinessAssessment(
        score=score,
        zone=zone,
        level=level,
        baseline_calibrating=baseline_calibrating,
        wearable_days_used=wearable_days_used,
        hrv_baseline=hrv_baseline,
        rhr_baseline=rhr_baseline,
        summary=summary,
        recommended_action=recommended_action,
    )


def should_debounce_readiness(
    previous_score: int | None,
    new_assessment: ReadinessAssessment,
) -> bool:
    """判断同日重复体征推送是否应防抖忽略（同色区且分差小于阈值）。"""
    if previous_score is None:
        return False
    previous_zone = _score_to_zone(previous_score)
    return (
        previous_zone == new_assessment.zone
        and abs(new_assessment.score - previous_score) < READINESS_DEBOUNCE_DELTA
    )


def build_active_recovery_day(
    today_day_index: int,
    *,
    status: str = "adjusted",
) -> DailyWorkout:
    """构造红灯主动恢复日课表（20 分钟 Zone 2 轻有氧 + 柔和核心放松）。"""
    recovery_exercises = [
        ExerciseItem(
            exercise_id="brisk_incline_walk",
            name="低冲击坡度快走 / 轻松步行",
            sets=1,
            duration_seconds=600,
            rest_seconds=60,
            coach_note="保持心率 Zone 2 轻松可对话强度，做 2 组累计 20 分钟",
        ),
        ExerciseItem(
            exercise_id="dead_bug",
            name="呼吸与柔和核心放松",
            sets=2,
            reps_min=8,
            reps_max=10,
            rest_seconds=45,
            coach_note="配合深呼吸温和激活，全程零痛感",
        ),
    ]
    return DailyWorkout(
        day_index=today_day_index,
        focus="红灯主动恢复（20min Zone 2 + 动态拉伸）",
        exercises=recovery_exercises,
        status=status,  # type: ignore[arg-type]
    )


def _build_active_recovery_day(
    today_day_index: int,
    *,
    status: str,
) -> DailyWorkout:
    return build_active_recovery_day(today_day_index, status=status)


def build_deload_day(original_day: DailyWorkout) -> DailyWorkout:
    """基于原始周模板单日课表执行黄灯降载（组数缩减约 25%，锁死 RPE ≤ 7，不叠乘）。"""
    adjusted_exercises: list[ExerciseItem] = []
    for ex in original_day.exercises:
        reduced_sets = min(ex.sets, max(2, round(ex.sets * 0.75)))
        note = ex.coach_note.strip()
        if _YELLOW_COACH_NOTE not in note:
            note = f"{note} {_YELLOW_COACH_NOTE}".strip()
        adjusted_exercises.append(
            ex.model_copy(
                deep=True,
                update={"sets": reduced_sets, "coach_note": note},
            )
        )
    return original_day.model_copy(
        deep=True,
        update={"exercises": adjusted_exercises, "status": "adjusted"},
    )


def compute_daily_override(
    original_day: DailyWorkout,
    *,
    mode: OverrideMode,
    consecutive_red_days: int = 0,
) -> DailyWorkout:
    """基于周模板原始单日课表计算指定覆盖模式下的当日生效课表（纯函数，绝不叠乘）。"""
    if mode == "keep":
        return original_day.model_copy(deep=True)
    if mode == "deload":
        return build_deload_day(original_day)
    recovery_status = "skipped_recovery" if consecutive_red_days >= 1 else "adjusted"
    return build_active_recovery_day(original_day.day_index, status=recovery_status)


def apply_daily_adjustment(
    plan: WorkoutPlan,
    *,
    today_day_index: int,
    assessment: ReadinessAssessment,
    consecutive_red_days: int = 0,
) -> tuple[WorkoutPlan, DailyWorkout | None, bool, str]:
    """根据准备度评估对周训练计划执行 0-Token 确定性日级调课（兼容旧签名，供单日覆盖复用）。"""
    today_workout = next(
        (day for day in plan.weekly_schedule if day.day_index == today_day_index),
        None,
    )
    if today_workout is None or assessment.zone == "green":
        return plan, today_workout, False, "今日状态良好或为休息日，沿用原计划。"

    other_days = [
        day.model_copy(deep=True)
        for day in plan.weekly_schedule
        if day.day_index != today_day_index
    ]

    if assessment.zone == "yellow":
        updated_day = build_deload_day(today_workout)
        new_schedule = sorted([*other_days, updated_day], key=lambda d: d.day_index)
        updated_plan = plan.model_copy(deep=True, update={"weekly_schedule": new_schedule})
        summary = (
            f"黄灯降载：今日周{today_day_index}各动作组数已缩减约 25%，"
            "并锁死 RPE ≤ 7 以控制疲劳累积。"
        )
        return updated_plan, updated_day, True, summary

    # 红灯主动恢复：按日覆盖，不改写周模板其他日期
    recovery_status = "skipped_recovery" if consecutive_red_days >= 1 else "adjusted"
    recovery_day = build_active_recovery_day(today_day_index, status=recovery_status)
    new_schedule = sorted([*other_days, recovery_day], key=lambda d: d.day_index)
    updated_plan = plan.model_copy(deep=True, update={"weekly_schedule": new_schedule})
    if consecutive_red_days >= 1:
        summary = (
            f"红灯主动恢复（连续红灯恢复期）：今日周{today_day_index}已置换为 "
            "20 分钟轻有氧与动态拉伸，仅覆盖今天并豁免周级 Deload 失败惩罚，不影响后续周模板。"
        )
    else:
        summary = (
            f"红灯主动恢复：今日周{today_day_index}已置换为 20 分钟轻有氧与动态拉伸，"
            "仅覆盖今天，不影响后续周模板安排。"
        )
    return updated_plan, recovery_day, True, summary
