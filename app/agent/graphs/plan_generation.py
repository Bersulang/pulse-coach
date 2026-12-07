from typing import Any

from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from app.agent.nodes.hydration import hydration_node, safe_fallback_node
from app.agent.nodes.intake import intake_node, safety_triage_node
from app.agent.nodes.planners import dietitian_node, workout_planner_node
from app.agent.nodes.strategy import strategy_and_tools_node
from app.agent.nodes.validator import MAX_VALIDATION_RETRIES, head_coach_validator_node
from app.agent.state import PlanGenerationState


def hitl_approval_node(state: PlanGenerationState) -> dict[str, Any]:
    """HITL 挂起审批节点：通过 interrupt() 保存快照并推送交互卡片，等待用户确认微调。"""
    decision = interrupt(
        {
            "type": "plan_approval",
            "is_fallback": state.is_fallback,
            "policy_warnings": state.policy_warnings,
            "workout_plan": state.workout_plan.model_dump() if state.workout_plan else None,
            "diet_plan": state.diet_plan.model_dump() if state.diet_plan else None,
        }
    )

    approved = isinstance(decision, dict) and bool(decision.get("approved", True))
    if approved:
        return {
            "messages": [AIMessage(content="方案已确认生效，已同步至你的训练与饮食日历。")],
        }
    note = decision.get("feedback", "") if isinstance(decision, dict) else ""
    return {
        "messages": [
            AIMessage(content=f"已收到你的调整意见（{note or '暂不生效'}），可随时重新生成。")
        ],
    }


def _route_after_intake(state: PlanGenerationState) -> str:
    if state.safety_blocked or state.missing_tier1_fields:
        return END
    return "safety_triage"


def _route_after_safety(state: PlanGenerationState) -> str:
    if state.safety_blocked:
        return END
    return "strategy_and_tools"


def _route_after_strategy(state: PlanGenerationState) -> str | list[Send]:
    if state.safety_blocked:
        return END
    # 使用 Send() 动态并行派发双专家
    return [
        Send("workout_planner", state),
        Send("dietitian", state),
    ]


def _route_after_validation(state: PlanGenerationState) -> str | list[Send]:
    if not state.validation_errors:
        return "hydration"
    if state.retry_count >= MAX_VALIDATION_RETRIES:
        return "safe_fallback"

    # 定向局部重跑：仅重算报错的分支，避免健康分支白烧 Token
    targets = {issue.target for issue in state.validation_errors}
    sends: list[Send] = []
    if "both" in targets or "workout" in targets:
        sends.append(Send("workout_planner", state))
    if "both" in targets or "diet" in targets:
        sends.append(Send("dietitian", state))
    return sends


# 显式登记 Checkpointer 允许反序列化的领域 DTO 白名单（防反序列化安全警告与未来严格模式阻断）
_ALLOWED_MSGPACK_MODULES: tuple[tuple[str, str], ...] = (
    ("app.schemas.fitness", "UserProfile"),
    ("app.schemas.fitness", "GoalPolicy"),
    ("app.schemas.fitness", "MacroTargets"),
    ("app.schemas.fitness", "ValidationIssue"),
    ("app.schemas.fitness", "ExerciseCandidate"),
    ("app.schemas.fitness", "FoodCandidate"),
    ("app.schemas.fitness", "EvidenceItem"),
    ("app.schemas.fitness", "EvidenceCitation"),
    ("app.schemas.fitness", "ExerciseDraft"),
    ("app.schemas.fitness", "ExerciseItem"),
    ("app.schemas.fitness", "DailyWorkoutDraft"),
    ("app.schemas.fitness", "DailyWorkout"),
    ("app.schemas.fitness", "WorkoutPlanDraft"),
    ("app.schemas.fitness", "WorkoutPlan"),
    ("app.schemas.fitness", "MealFoodDraft"),
    ("app.schemas.fitness", "MealFoodItem"),
    ("app.schemas.fitness", "MealDraft"),
    ("app.schemas.fitness", "MealItem"),
    ("app.schemas.fitness", "DietPlanDraft"),
    ("app.schemas.fitness", "DietPlan"),
)


def build_checkpoint_serializer() -> JsonPlusSerializer:
    """构造带领域模型白名单的 Checkpointer 序列化器（MemorySaver 与 PG 共用）。"""
    return JsonPlusSerializer(allowed_msgpack_modules=_ALLOWED_MSGPACK_MODULES)


def build_plan_generation_graph(
    checkpointer: BaseCheckpointSaver[Any] | None = None,
):
    """组装链路一主规划编排图（PlanGenerationGraph）。"""
    builder = StateGraph(PlanGenerationState)

    builder.add_node("intake", intake_node)
    builder.add_node("safety_triage", safety_triage_node)
    builder.add_node("strategy_and_tools", strategy_and_tools_node)
    builder.add_node("workout_planner", workout_planner_node)
    builder.add_node("dietitian", dietitian_node)
    # defer=True 确保并行 Fan-out 全部完成后才执行一次 Fan-in 仲裁；定向单边重跑时同样只执行一次
    builder.add_node("head_coach_validator", head_coach_validator_node, defer=True)
    builder.add_node("safe_fallback", safe_fallback_node)
    builder.add_node("hydration", hydration_node)
    builder.add_node("hitl_approval", hitl_approval_node)

    builder.add_edge(START, "intake")
    builder.add_conditional_edges(
        "intake",
        _route_after_intake,
        {"safety_triage": "safety_triage", END: END},
    )
    builder.add_conditional_edges(
        "safety_triage",
        _route_after_safety,
        {"strategy_and_tools": "strategy_and_tools", END: END},
    )
    builder.add_conditional_edges(
        "strategy_and_tools",
        _route_after_strategy,
        ["workout_planner", "dietitian", END],
    )
    builder.add_edge("workout_planner", "head_coach_validator")
    builder.add_edge("dietitian", "head_coach_validator")
    builder.add_conditional_edges(
        "head_coach_validator",
        _route_after_validation,
        ["workout_planner", "dietitian", "hydration", "safe_fallback"],
    )
    builder.add_edge("safe_fallback", "hydration")
    builder.add_edge("hydration", "hitl_approval")
    builder.add_edge("hitl_approval", END)

    saver = checkpointer or MemorySaver(serde=build_checkpoint_serializer())
    return builder.compile(checkpointer=saver)
