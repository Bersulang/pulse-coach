from typing import Any

from langchain_core.messages import AIMessage

from app.agent.state import PlanGenerationState
from app.tools.filtering import filter_exercises, filter_foods, retrieve_evidence
from app.tools.metabolism import build_goal_policy, calculate_metabolism


def strategy_and_tools_node(state: PlanGenerationState) -> dict[str, Any]:
    """节点 3（0 Token）：策略路由、降级代谢钳位、三库硬过滤与内存循证检索。"""
    profile = state.user_profile
    if profile is None:
        raise ValueError("StrategyAndToolsNode 执行前 user_profile 不能为空")

    policy, policy_warnings = build_goal_policy(profile)
    metabolism = calculate_metabolism(profile, policy)
    ex_result = filter_exercises(profile, policy)

    all_warnings = [
        *policy_warnings,
        *metabolism.warnings,
        *ex_result.warnings,
    ]

    # 空池安全终态（v1.3 5.2 节）：多部位伤病叠加导致无安全可用动作时直接转诊终止
    if ex_result.is_empty:
        referral_msg = (
            "【安全提示】你当前的伤病与器材组合在过滤后已无安全可用的训练动作，"
            "超出 AI 自动编排的安全边界，建议先咨询线下物理治疗师或运动康复专家进行个体化评估。"
        )
        return {
            "goal_policy": policy,
            "policy_warnings": all_warnings,
            "bmr": metabolism.bmr,
            "tdee_target": metabolism.tdee_target,
            "macro_targets": metabolism.macro_targets,
            "data_confidence": metabolism.data_confidence,
            "available_exercises": [],
            "safety_blocked": True,
            "safety_message": referral_msg,
            "messages": [AIMessage(content=referral_msg)],
        }

    foods = filter_foods(profile)
    evidence = retrieve_evidence(profile, policy)

    return {
        "goal_policy": policy,
        "policy_warnings": all_warnings,
        "bmr": metabolism.bmr,
        "tdee_target": metabolism.tdee_target,
        "macro_targets": metabolism.macro_targets,
        "data_confidence": metabolism.data_confidence,
        "available_exercises": list(ex_result.candidates),
        "available_foods": list(foods),
        "evidence_context": list(evidence),
        "validation_errors": [],
        "retry_count": 0,
        "is_fallback": False,
    }
