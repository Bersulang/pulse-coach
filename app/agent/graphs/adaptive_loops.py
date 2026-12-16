from datetime import date
from typing import Any

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.schemas.fitness import DailyWorkout, GoalPolicy, UserProfile, WorkoutPlan
from app.schemas.telemetry import (
    BiometricInput,
    DailyAdaptResult,
    OverrideMode,
    ReadinessAssessment,
    WeeklyAdaptResult,
)
from app.tools.progression import evaluate_weekly_adaptation
from app.tools.readiness import (
    assess_readiness,
    compute_daily_override,
    should_debounce_readiness,
)
from app.tools.safety import evaluate_safety_triage

_CASUAL_PREFIX_BY_ZONE: dict[str, str] = {
    "green": "今天状态很棒，照常按原定节奏开心练就好！",
    "yellow": "今天身体稍微有点疲惫，已经帮你减少了部分训练组数，轻松保质完成就行。",
    "red": "今天先好好放松恢复，已帮你换成轻松步行和拉伸，不用勉强自己。",
}


class DailyAdaptState(BaseModel):
    """链路三日级动态调课编排子图状态（0-Token 确定性状态机）。"""

    local_date: date
    today_day_index: int = Field(ge=1, le=7)
    today_input: BiometricInput
    user_profile: UserProfile | None = None
    active_workout_plan: WorkoutPlan | None = None
    effective_today_workout: DailyWorkout | None = None
    history_biometrics: list[dict[str, Any]] = Field(default_factory=list)
    previous_readiness_score: int | None = None
    prev_workout_rpe: int | None = None
    already_completed_today: bool = False
    consecutive_red_days: int = 0
    safety_blocked: bool = False
    safety_message: str | None = None
    readiness: ReadinessAssessment | None = None
    original_day: DailyWorkout | None = None
    override_mode: OverrideMode | None = None
    result: DailyAdaptResult | None = None


def _collect_target_muscles_from_day(day: DailyWorkout | None) -> list[str]:
    """从单日课表提取全部目标肌群（保序去重），用于 DOMS 精准匹配。"""
    if day is None:
        return []
    muscles: list[str] = []
    seen: set[str] = set()
    for ex in day.exercises:
        for muscle in ex.target_muscles:
            if muscle not in seen:
                seen.add(muscle)
                muscles.append(muscle)
    return muscles


def _collect_today_target_muscles(
    plan: WorkoutPlan | None,
    today_day_index: int,
    effective_today: DailyWorkout | None = None,
) -> list[str]:
    """提取当日生效课表目标肌群（优先 effective_today，否则回落周模板）。"""
    if effective_today is not None:
        return _collect_target_muscles_from_day(effective_today)
    if plan is None:
        return []
    today_day = next(
        (day for day in plan.weekly_schedule if day.day_index == today_day_index),
        None,
    )
    return _collect_target_muscles_from_day(today_day)


def _adapt_summary_for_user_mode(
    raw_summary: str,
    *,
    assessment: ReadinessAssessment,
    user_mode: str,
) -> str:
    """按用户认知档位（casual / standard / pro）调整调课说明话术。"""
    if user_mode == "casual":
        prefix = _CASUAL_PREFIX_BY_ZONE[assessment.zone]
        return f"{prefix} {raw_summary}"
    if user_mode == "pro":
        return (
            f"{raw_summary} "
            f"(Score={assessment.score}, HRV_base={assessment.hrv_baseline}, "
            f"RHR_base={assessment.rhr_baseline})"
        )
    return raw_summary


def safety_precheck(state: DailyAdaptState) -> dict[str, Any]:
    """0-Token 医疗安全前置闸门：高危红线或主诉症状直接熔断并短路。"""
    triage = evaluate_safety_triage(
        profile=state.user_profile,
        raw_text=state.today_input.complaint_text,
    )
    if triage.blocked:
        return {
            "safety_blocked": True,
            "safety_message": triage.message,
            "result": DailyAdaptResult(
                local_date=state.local_date,
                safety_blocked=True,
                safety_message=triage.message,
                adjustment_summary=triage.message or "触发医疗安全熔断",
            ),
        }
    return {"safety_blocked": False, "safety_message": None}


def _route_after_safety(state: DailyAdaptState) -> str:
    return END if state.safety_blocked else "assess_and_adjust"


def assess_and_adjust(state: DailyAdaptState) -> dict[str, Any]:
    """0-Token 综合准备度评估 + 已完赛防篡改 + 同日防抖 + 按日期单日覆盖计算（不污染周模板）。"""
    target_muscles = _collect_today_target_muscles(
        state.active_workout_plan,
        state.today_day_index,
        effective_today=state.effective_today_workout,
    )
    effective_input = (
        state.today_input
        if state.today_input.local_date is not None
        else state.today_input.model_copy(update={"local_date": state.local_date})
    )
    assessment = assess_readiness(
        today_input=effective_input,
        history_logs=state.history_biometrics,
        prev_workout_rpe=state.prev_workout_rpe,
        target_muscles=target_muscles,
        baseline_sleep_hours=(
            state.user_profile.baseline_sleep_hours if state.user_profile is not None else None
        ),
    )

    if state.already_completed_today:
        return {
            "readiness": assessment,
            "result": DailyAdaptResult(
                local_date=state.local_date,
                already_completed_today=True,
                readiness=assessment,
                plan_adjusted=False,
                adjustment_summary="今日训练已完成打卡，已记录最新体征但不再回改已完成课表。",
            ),
        }

    if should_debounce_readiness(state.previous_readiness_score, assessment):
        return {
            "readiness": assessment,
            "result": DailyAdaptResult(
                local_date=state.local_date,
                debounced_no_change=True,
                readiness=assessment,
                plan_adjusted=False,
                adjustment_summary="同日体征波动未超阈值，维持当前今日课表不变。",
                adjusted_day=state.effective_today_workout,
            ),
        }

    if state.active_workout_plan is None:
        return {
            "readiness": assessment,
            "result": DailyAdaptResult(
                local_date=state.local_date,
                readiness=assessment,
                plan_adjusted=False,
                adjustment_summary=assessment.recommended_action,
            ),
        }

    # 始终以周模板原始单日作为计算基线，严禁在已降载课表上二次叠乘
    original_day = next(
        (
            day
            for day in state.active_workout_plan.weekly_schedule
            if day.day_index == state.today_day_index
        ),
        None,
    )
    if original_day is None or assessment.zone == "green":
        raw_summary = "今日状态良好或为休息日，沿用原计划。"
        adjusted = False
        override_mode: OverrideMode | None = None
        adjusted_day = original_day
    elif assessment.zone == "yellow":
        override_mode = "deload"
        adjusted_day = compute_daily_override(original_day, mode="deload")
        adjusted = True
        raw_summary = (
            f"黄灯降载：今日周{state.today_day_index}各动作组数已缩减约 25%，"
            "并锁死 RPE ≤ 7 以控制疲劳累积（仅覆盖今天，不影响后续周模板）。"
        )
    else:
        override_mode = "active_recovery"
        adjusted_day = compute_daily_override(
            original_day,
            mode="active_recovery",
            consecutive_red_days=state.consecutive_red_days,
        )
        adjusted = True
        if state.consecutive_red_days >= 1:
            raw_summary = (
                f"红灯主动恢复（连续红灯恢复期）：今日周{state.today_day_index}已置换为 "
                "20 分钟轻有氧与动态拉伸（仅覆盖今天，豁免周级 Deload 失败惩罚）。"
            )
        else:
            raw_summary = (
                f"红灯主动恢复：今日周{state.today_day_index}已置换为 "
                "20 分钟轻有氧与动态拉伸（仅覆盖今天，不影响后续周模板）。"
            )

    user_mode = state.user_profile.user_mode if state.user_profile is not None else "standard"
    summary = _adapt_summary_for_user_mode(
        raw_summary,
        assessment=assessment,
        user_mode=user_mode,
    )

    return {
        "readiness": assessment,
        "original_day": original_day,
        "override_mode": override_mode,
        "result": DailyAdaptResult(
            local_date=state.local_date,
            readiness=assessment,
            plan_adjusted=adjusted,
            adjustment_summary=summary,
            adjusted_day=adjusted_day,
        ),
    }


def build_daily_autoregulation_graph():
    """组装链路三日级动态自适配子图（0-Token，无需 Checkpointer）。"""
    builder = StateGraph(DailyAdaptState)
    builder.add_node("safety_precheck", safety_precheck)
    builder.add_node("assess_and_adjust", assess_and_adjust)

    builder.add_edge(START, "safety_precheck")
    builder.add_conditional_edges(
        "safety_precheck",
        _route_after_safety,
        {END: END, "assess_and_adjust": "assess_and_adjust"},
    )
    builder.add_edge("assess_and_adjust", END)
    return builder.compile()


class WeeklyAdaptState(BaseModel):
    """链路四周级自适应复盘编排子图状态（0-Token 确定性状态机）。"""

    evaluated_date: date
    user_profile: UserProfile
    goal_policy: GoalPolicy
    current_tdee_target: float
    bmr: float
    history_days: int
    biometric_logs: list[dict[str, Any]] = Field(default_factory=list)
    diet_logs: list[dict[str, Any]] = Field(default_factory=list)
    workout_logs: list[dict[str, Any]] = Field(default_factory=list)
    consecutive_deficit_weeks: int = 0
    result: WeeklyAdaptResult | None = None


def evaluate_weekly(state: WeeklyAdaptState) -> dict[str, Any]:
    """0-Token 周级复盘节点：训练双渐进决策 + 三重抗噪门控 EMA TDEE 校准。"""
    res = evaluate_weekly_adaptation(
        evaluated_date=state.evaluated_date,
        profile=state.user_profile,
        policy=state.goal_policy,
        current_tdee_target=state.current_tdee_target,
        bmr=state.bmr,
        history_days=state.history_days,
        biometric_logs=state.biometric_logs,
        diet_logs=state.diet_logs,
        workout_logs=state.workout_logs,
        consecutive_deficit_weeks=state.consecutive_deficit_weeks,
    )
    return {"result": res}


def build_weekly_adaptation_graph():
    """组装链路四周级自适应演进子图（0-Token，无需 Checkpointer）。"""
    builder = StateGraph(WeeklyAdaptState)
    builder.add_node("evaluate_weekly", evaluate_weekly)
    builder.add_edge(START, "evaluate_weekly")
    builder.add_edge("evaluate_weekly", END)
    return builder.compile()
