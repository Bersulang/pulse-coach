from langchain_core.messages import HumanMessage
from langgraph.types import Command

from app.agent.graphs import build_plan_generation_graph
from app.agent.nodes.intake import UserProfilePatch, merge_user_profile
from app.core.mock_llm import FakeStructuredChatModel


async def test_graph_parallel_targeted_retry_and_hitl_resume() -> None:
    graph = build_plan_generation_graph()
    cfg = {"configurable": {"thread_id": "test_targeted_retry", "use_mock": True}}

    trace: list[str] = []
    async for chunk in graph.astream(
        {
            "user_id": "u_1",
            "messages": [
                HumanMessage(content="男28岁，膝盖痛，家里有哑铃，想减脂，确认无高危病史")
            ],
        },
        config=cfg,
    ):
        trace.extend(chunk.keys())

    # 首轮并行双专家 → 主教练拦截训练分支 → 仅定向重跑 workout_planner（dietitian 不重跑）
    assert trace == [
        "intake",
        "safety_triage",
        "strategy_and_tools",
        "workout_planner",
        "dietitian",
        "head_coach_validator",
        "workout_planner",
        "head_coach_validator",
        "hydration",
        "__interrupt__",
    ]

    resumed = await graph.ainvoke(Command(resume={"approved": True}), config=cfg)
    assert resumed["is_fallback"] is False
    assert resumed["workout_plan"].citations
    assert resumed["diet_plan"].actual_calories > 0


async def test_graph_retry_exhaustion_routes_to_safe_fallback() -> None:
    graph = build_plan_generation_graph()
    cfg = {
        "configurable": {
            "thread_id": "test_fallback",
            "llm_override": FakeStructuredChatModel(always_fail_workout=True),
        }
    }

    trace: list[str] = []
    async for chunk in graph.astream(
        {
            "user_id": "u_2",
            "messages": [HumanMessage(content="男30岁，有杠铃，练力量，确认无高危病史")],
        },
        config=cfg,
    ):
        trace.extend(chunk.keys())

    assert "safe_fallback" in trace
    assert "__interrupt__" in trace

    state = await graph.aget_state(cfg)
    assert state.values["retry_count"] == 3
    assert state.values["is_fallback"] is True
    assert state.values["workout_plan"] is not None
    assert state.values["diet_plan"] is not None


async def test_graph_medical_red_flag_short_circuits_at_intake() -> None:
    graph = build_plan_generation_graph()
    cfg = {"configurable": {"thread_id": "test_medical_block", "use_mock": True}}

    trace: list[str] = []
    async for chunk in graph.astream(
        {"user_id": "u_3", "messages": [HumanMessage(content="我有严重心脏病和运动胸痛")]},
        config=cfg,
    ):
        trace.extend(chunk.keys())

    assert trace == ["intake"]
    state = await graph.aget_state(cfg)
    assert state.values["safety_blocked"] is True


async def test_multiturn_intake_patch_preserves_prior_fields() -> None:
    p1 = merge_user_profile(
        None,
        UserProfilePatch(
            gender="male",
            training_level="advanced",
            cooking_condition="eat_out",
            raw_notes="不吃香菜",
        ),
    )
    p2 = merge_user_profile(p1, UserProfilePatch(weight_kg=76, raw_notes="晚间训练"))
    assert p2.training_level == "advanced"
    assert p2.cooking_condition == "eat_out"
    assert p2.weight_kg == 76
    assert "不吃香菜" in p2.raw_notes and "晚间训练" in p2.raw_notes

    graph = build_plan_generation_graph()
    cfg = {"configurable": {"thread_id": "test_multiturn", "use_mock": True}}

    turn1 = await graph.ainvoke(
        {"user_id": "u_4", "messages": [HumanMessage(content="男28岁，有哑铃，想减脂")]},
        config=cfg,
    )
    assert "parq_confirmed" in turn1["missing_tier1_fields"]

    trace2: list[str] = []
    async for chunk in graph.astream(
        {"messages": [HumanMessage(content="确认无高危病史")]},
        config=cfg,
    ):
        trace2.extend(chunk.keys())
    assert "hydration" in trace2 and "__interrupt__" in trace2
