import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.schemas.fitness import GoalPolicy, UserProfile
from app.schemas.telemetry import ProgressionAction, WeeklyAdaptResult

MIN_HISTORY_DAYS_FOR_TDEE = 14
MIN_WEIGHT_DAYS_PER_WEEK = 3
MIN_FINE_DIET_RATE = 0.70
MAX_WEEKLY_TDEE_DELTA_KCAL = 150.0
MIN_MEANINGFUL_TDEE_DELTA_KCAL = 50.0
KCAL_PER_KG_BODYWEIGHT = 7700.0

_WEEK_LOOKBACK_DAYS = 7
_EMA_LOOKBACK_DAYS = 21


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


def compute_ema(values: Sequence[float], alpha: float = 0.25) -> list[float]:
    """计算标准指数移动平均（EMA）序列。"""
    if not 0.0 < alpha <= 1.0:
        raise ValueError("EMA 平滑系数 alpha 必须在 (0, 1] 区间内")
    if not values:
        return []

    ema_series: list[float] = [float(values[0])]
    for raw in values[1:]:
        ema_series.append(alpha * float(raw) + (1.0 - alpha) * ema_series[-1])
    return ema_series


def _evaluate_training_progression(
    workout_logs: Sequence[Any],
    *,
    consecutive_deficit_weeks: int,
) -> tuple[ProgressionAction, str]:
    """独立于饮食稀疏度的训练双渐进与减载决策（豁免 skipped_recovery 惩罚）。"""
    valid_logs = [log for log in workout_logs if _get_field(log, "status") != "skipped_recovery"]
    skipped_recovery_count = len(workout_logs) - len(valid_logs)
    valid_sessions = len(valid_logs)

    rpe_values = [
        rpe for log in valid_logs if (rpe := _to_float(_get_field(log, "rpe_score"))) is not None
    ]
    avg_rpe = (sum(rpe_values) / len(rpe_values)) if rpe_values else None

    total_checks = 0
    failed_checks = 0
    for log in valid_logs:
        sets_detail = _get_field(log, "sets_detail") or []
        if sets_detail:
            for item in sets_detail:
                total_checks += 1
                if not bool(_get_field(item, "hit_target", True)):
                    failed_checks += 1
        else:
            total_checks += 1
            if _get_field(log, "status") != "completed":
                failed_checks += 1

    failed_rate = (failed_checks / total_checks) if total_checks > 0 else 0.0
    exempt_note = (
        f"（已豁免 {skipped_recovery_count} 次 skipped_recovery 恢复课）"
        if skipped_recovery_count > 0
        else ""
    )

    if consecutive_deficit_weeks > 8 and avg_rpe is not None and avg_rpe >= 8.5:
        return (
            "diet_break",
            f"已连续减脂 {consecutive_deficit_weeks} 周且近周平均 RPE={avg_rpe:.1f} ≥ 8.5，"
            f"建议插入 1 周 Diet Break 并维持训练质量{exempt_note}。",
        )

    if (avg_rpe is not None and avg_rpe >= 9.5) or (valid_sessions >= 4 and failed_rate >= 0.5):
        rpe_desc = f"平均 RPE={avg_rpe:.1f}" if avg_rpe is not None else "高疲劳信号"
        return (
            "deload",
            f"检测到过度疲劳或连续未达标（有效课次 {valid_sessions}，{rpe_desc}，"
            f"未达标率 {failed_rate:.0%}），触发 Deload 减载周：训练容量 -30%、负重 -10%"
            f"{exempt_note}。",
        )

    if valid_sessions >= 2 and (avg_rpe is None or avg_rpe <= 8.0) and failed_rate <= 0.15:
        rpe_desc = f"平均 RPE={avg_rpe:.1f}" if avg_rpe is not None else "RPE 受控"
        return (
            "progress",
            f"训练稳定达标（有效课次 {valid_sessions}，{rpe_desc}，"
            f"达标率 {1.0 - failed_rate:.0%}），执行双渐进超负荷：下周优先增加次数或加重 2.5%~5%"
            f"{exempt_note}。",
        )

    return (
        "maintain",
        f"当前有效训练课次 {valid_sessions}，建议下周维持现有负荷与容量继续巩固动作质量"
        f"{exempt_note}。",
    )


def _desired_weekly_kg_delta(policy: GoalPolicy, ref_weight_kg: float) -> float:
    """根据目标策略计算期望周体重变化（kg/周）：减脂为负、增肌为正、重组/力量/耐力近似为 0。"""
    if policy.weekly_weight_change_pct_range is None:
        return 0.0

    low_pct, high_pct = policy.weekly_weight_change_pct_range
    mid_pct = (abs(low_pct) + abs(high_pct)) / 2.0
    if policy.goal in ("fat_loss", "weight_loss"):
        return -mid_pct * ref_weight_kg
    if policy.goal == "hypertrophy":
        return mid_pct * ref_weight_kg
    return 0.0


def evaluate_weekly_adaptation(
    *,
    evaluated_date: date,
    profile: UserProfile,
    policy: GoalPolicy,
    current_tdee_target: float,
    bmr: float,
    history_days: int,
    biometric_logs: Sequence[Any],
    diet_logs: Sequence[Any],
    workout_logs: Sequence[Any],
    consecutive_deficit_weeks: int = 0,
) -> WeeklyAdaptResult:
    """0-Token 周级自适应复盘：训练双渐进决策 + 三重抗噪门控 EMA TDEE 校准。"""
    progression_action, progression_summary = _evaluate_training_progression(
        workout_logs,
        consecutive_deficit_weeks=consecutive_deficit_weeks,
    )

    week_start = evaluated_date - timedelta(days=_WEEK_LOOKBACK_DAYS - 1)
    ema_start = evaluated_date - timedelta(days=_EMA_LOOKBACK_DAYS - 1)

    weekly_weight_dates: set[date] = set()
    ema_weights_by_date: dict[date, list[float]] = defaultdict(list)

    for log in biometric_logs:
        weight = _to_float(_get_field(log, "weight_kg"))
        log_date = _to_date(_get_field(log, "local_date"))
        if weight is None or log_date is None or log_date > evaluated_date:
            continue
        if log_date >= week_start:
            weekly_weight_dates.add(log_date)
        if log_date >= ema_start:
            ema_weights_by_date[log_date].append(weight)

    fine_diet_dates: set[date] = set()
    for log in diet_logs:
        log_date = _to_date(_get_field(log, "local_date"))
        precision = _get_field(log, "logging_precision")
        if (
            log_date is not None
            and week_start <= log_date <= evaluated_date
            and precision == "fine"
        ):
            fine_diet_dates.add(log_date)

    valid_weight_days = len(weekly_weight_dates)
    fine_diet_rate = min(1.0, round(len(fine_diet_dates) / float(_WEEK_LOOKBACK_DAYS), 2))
    tdee_gate_passed = (
        history_days >= MIN_HISTORY_DAYS_FOR_TDEE
        and valid_weight_days >= MIN_WEIGHT_DAYS_PER_WEEK
        and fine_diet_rate >= MIN_FINE_DIET_RATE
    )

    prev_tdee = round(current_tdee_target, 1)
    tdee_adjusted = False
    new_tdee_target = prev_tdee
    tdee_reason: str

    if progression_action == "diet_break":
        if policy.calorie_delta_pct < 0 and (1.0 + policy.calorie_delta_pct) > 0:
            new_tdee_target = round(current_tdee_target / (1.0 + policy.calorie_delta_pct), 1)
            tdee_adjusted = True
            tdee_reason = (
                f"长周期减脂触发 1 周 Diet Break，目标热量临时回调至维持水平 "
                f"{new_tdee_target:.1f} kcal。"
            )
        else:
            tdee_reason = "触发减压恢复周，当前非热量缺口模式，维持原目标热量。"
    elif not tdee_gate_passed:
        failed_reasons: list[str] = []
        if history_days < MIN_HISTORY_DAYS_FOR_TDEE:
            failed_reasons.append(
                f"建档运行天数不足（{history_days}/{MIN_HISTORY_DAYS_FOR_TDEE} 天）"
            )
        if valid_weight_days < MIN_WEIGHT_DAYS_PER_WEEK:
            failed_reasons.append(
                f"近 7 天有效体重记录不足（{valid_weight_days}/{MIN_WEIGHT_DAYS_PER_WEEK} 天）"
            )
        if fine_diet_rate < MIN_FINE_DIET_RATE:
            failed_reasons.append(
                f"近 7 天精细饮食记录率不足（{fine_diet_rate:.0%} < {MIN_FINE_DIET_RATE:.0%}，"
                "已剔除 rough 粗略记餐）"
            )
        tdee_reason = (
            "未通过周级自适应 TDEE 数据门控，热量目标保持锁定：" + "；".join(failed_reasons) + "。"
        )
    else:
        ordered_dates = sorted(ema_weights_by_date)
        daily_weights = [
            (d, sum(ema_weights_by_date[d]) / len(ema_weights_by_date[d])) for d in ordered_dates
        ]
        if len(daily_weights) < 2:
            tdee_reason = "有效体重时间跨度不足 2 天，暂锁定当前热量目标。"
        else:
            ema_series = compute_ema([w for _, w in daily_weights])
            span_days = (daily_weights[-1][0] - daily_weights[0][0]).days
            weekly_kg_delta = (ema_series[-1] - ema_series[0]) / max(span_days / 7.0, 1.0)
            ref_weight = profile.weight_kg if profile.weight_kg is not None else ema_series[-1]
            desired_weekly_kg_delta = _desired_weekly_kg_delta(policy, ref_weight)

            raw_delta = (desired_weekly_kg_delta - weekly_kg_delta) * KCAL_PER_KG_BODYWEIGHT / 7.0
            if abs(raw_delta) < MIN_MEANINGFUL_TDEE_DELTA_KCAL:
                tdee_reason = (
                    f"EMA 体重周变化 {weekly_kg_delta:+.2f} kg/周（期望 "
                    f"{desired_weekly_kg_delta:+.2f} kg/周），估算调幅 {raw_delta:+.0f} kcal "
                    f"小于 {MIN_MEANINGFUL_TDEE_DELTA_KCAL:.0f} kcal 抗噪阈值，维持原目标热量。"
                )
            else:
                clamped_delta = max(
                    -MAX_WEEKLY_TDEE_DELTA_KCAL,
                    min(MAX_WEEKLY_TDEE_DELTA_KCAL, raw_delta),
                )
                candidate = round(current_tdee_target + clamped_delta, 1)
                floor_hit = False
                if policy.calorie_floor == "bmr" and candidate < bmr:
                    candidate = round(bmr, 1)
                    floor_hit = True

                if abs(candidate - prev_tdee) < 0.1:
                    tdee_adjusted = False
                    new_tdee_target = prev_tdee
                    tdee_reason = (
                        f"EMA 体重周变化 {weekly_kg_delta:+.2f} kg/周，但受 BMR 下限保护"
                        f"（{bmr:.1f} kcal）无法继续下调热量，"
                        "建议通过增加日常步数（NEAT）扩大消耗。"
                    )
                else:
                    tdee_adjusted = True
                    new_tdee_target = candidate
                    floor_note = f"（已触及 BMR 下限 {bmr:.1f} kcal 钳位）" if floor_hit else ""
                    tdee_reason = (
                        f"EMA 体重周变化 {weekly_kg_delta:+.2f} kg/周"
                        f"（期望 {desired_weekly_kg_delta:+.2f} kg/周），"
                        f"按限幅 ±{MAX_WEEKLY_TDEE_DELTA_KCAL:.0f} kcal 规则"
                        f"调整目标热量 {prev_tdee:.1f} → {new_tdee_target:.1f} kcal{floor_note}。"
                    )

    return WeeklyAdaptResult(
        evaluated_date=evaluated_date,
        history_days=history_days,
        valid_weight_days=valid_weight_days,
        fine_diet_rate=fine_diet_rate,
        tdee_gate_passed=tdee_gate_passed,
        tdee_adjusted=tdee_adjusted,
        previous_tdee_target=prev_tdee,
        new_tdee_target=new_tdee_target,
        tdee_reason=tdee_reason,
        progression_action=progression_action,
        progression_summary=progression_summary,
        summary_message=f"{progression_summary} {tdee_reason}",
    )
