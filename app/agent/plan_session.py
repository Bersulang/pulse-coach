import logging
from typing import Any, Protocol

from langgraph.types import Command
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import AppException, ErrorCode
from app.common.security import ByokCredentials
from app.core.database import AsyncSessionLocal
from app.core.repository import (
    activate_approved_plan,
    get_thread_run,
    update_thread_run_status,
)
from app.schemas.fitness import DietPlan, WorkoutPlan

logger = logging.getLogger(__name__)

# 节点完成后预告下一阶段，便于飞书进度卡片更平滑展示当前步骤
_NEXT_STAGE_HINT: dict[str, str] = {
    "intake": "safety_triage",
    "safety_triage": "strategy_and_tools",
    "strategy_and_tools": "parallel_planners",
    "workout_planner": "head_coach_validator",
    "dietitian": "head_coach_validator",
    "safe_fallback": "hydration",
}


class PlanProgressSink(Protocol):
    """主规划图执行进度输出抽象（HTTP 侧接 SSE 通道，飞书侧接进度卡片原地更新）。"""

    async def on_node_start(self, node: str) -> None: ...

    async def on_node_end(self, node: str, payload: dict[str, Any]) -> None: ...

    async def on_validation_retry(
        self,
        node: str,
        retry_count: int,
        issues: list[dict[str, Any]],
    ) -> None: ...

    async def on_fallback(self, node: str, message: str) -> None: ...

    async def on_safety_blocked(self, node: str, message: str) -> None: ...

    async def on_hitl_interrupt(self, node: str, payload: dict[str, Any]) -> None: ...

    async def on_done(self, final_status: str) -> None: ...

    async def on_error(
        self,
        code: int,
        message: str,
        detail: str | None = None,
    ) -> None: ...


class PlanApproveResult(BaseModel):
    """HITL 审批恢复并落库后的统一结果模型（HTTP 与飞书共用）。"""

    thread_id: str
    plan_id: str | None = None
    approved: bool
    plan_version: int
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None
    message: str


def build_plan_graph_config(
    thread_id: str,
    *,
    byok: ByokCredentials | None = None,
) -> dict[str, Any]:
    """构建主规划图 RunnableConfig（BYOK 密钥仅内存透传，不写入 Checkpointer 状态）。"""
    configurable: dict[str, Any] = {
        "thread_id": thread_id,
    }
    if byok is not None and byok.api_key is not None:
        configurable["byok_api_key"] = byok.api_key.get_secret_value()
        configurable["byok_base_url"] = byok.base_url
        configurable["byok_model"] = byok.model
    return {"configurable": configurable}


async def _persist_terminal_status(thread_id: str, status: str) -> None:
    try:
        async with AsyncSessionLocal() as session:
            await update_thread_run_status(session, thread_id, status)
            await session.commit()
    except Exception:
        logger.exception("写入 thread_runs 终态失败: thread_id=%s status=%s", thread_id, status)


def _extract_interrupt_payload(delta: Any) -> dict[str, Any]:
    """从 LangGraph __interrupt__ 增量中提取中断载荷（含预览方案与警告）。"""
    if isinstance(delta, (list, tuple)) and delta:
        first = delta[0]
        raw_val = getattr(first, "value", first)
        if isinstance(raw_val, dict):
            return dict(raw_val)
    elif isinstance(delta, dict):
        return dict(delta)
    return {}


async def run_plan_session(
    graph: Any,
    *,
    thread_id: str,
    graph_input: dict[str, Any],
    graph_config: dict[str, Any],
    sink: PlanProgressSink,
) -> str:
    """推进主规划编排图，按阶段推送进度，并保证异常分支正确落库 failed 状态。"""
    final_status = "completed"
    try:
        await sink.on_node_start("intake")
        async for chunk in graph.astream(graph_input, config=graph_config):
            for node_name, delta in chunk.items():
                if node_name == "__interrupt__":
                    final_status = "awaiting_approval"
                    payload = _extract_interrupt_payload(delta)
                    payload.setdefault("message", "方案已生成，请核对并确认生效")
                    await sink.on_hitl_interrupt("hitl_approval", payload)
                    continue

                if isinstance(delta, dict):
                    if delta.get("safety_blocked"):
                        final_status = "safety_blocked"
                        await sink.on_safety_blocked(
                            node_name,
                            delta.get("safety_message") or "触发医疗安全熔断",
                        )
                    elif delta.get("missing_tier1_fields"):
                        final_status = "needs_input"
                        await sink.on_node_end(
                            node_name,
                            {"missing_tier1_fields": delta["missing_tier1_fields"]},
                        )
                    elif node_name == "head_coach_validator" and delta.get("validation_errors"):
                        errs = delta["validation_errors"]
                        await sink.on_validation_retry(
                            node_name,
                            int(delta.get("retry_count", 0)),
                            [e.model_dump() for e in errs],
                        )
                    elif node_name == "safe_fallback":
                        await sink.on_fallback(
                            node_name,
                            "重试次数耗尽，已切换至确定性安全兜底模板",
                        )
                    else:
                        await sink.on_node_end(node_name, {"status": "ok"})
                        next_stage = _NEXT_STAGE_HINT.get(node_name)
                        if next_stage:
                            await sink.on_node_start(next_stage)

        await _persist_terminal_status(thread_id, final_status)
        await sink.on_done(final_status)
        return final_status
    except AppException as exc:
        # 业务异常（如上游模型超时）同样必须落日志，否则排障时只能看到卡片上的通用提示
        logger.warning(
            "主规划编排失败: thread_id=%s code=%s detail=%s",
            thread_id,
            exc.error.code,
            exc.detail,
            exc_info=True,
        )
        await _persist_terminal_status(thread_id, "failed")
        await sink.on_error(exc.error.code, exc.error.message, exc.detail)
        return "failed"
    except Exception:
        logger.exception("主规划编排执行异常: thread_id=%s", thread_id)
        await _persist_terminal_status(thread_id, "failed")
        await sink.on_error(ErrorCode.INTERNAL_ERROR.code, "服务内部异常", None)
        return "failed"


async def approve_plan_session(
    session: AsyncSession,
    graph: Any,
    *,
    thread_id: str,
    user_id: str,
    expected_version: int,
    approved: bool,
    feedback: str = "",
) -> PlanApproveResult:
    """HITL 断点恢复与原子生效服务：乐观锁校验 → Command(resume) → activate_approved_plan。"""
    run_row = await get_thread_run(session, thread_id)
    if run_row is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, f"未找到会话 {thread_id}")

    if expected_version != run_row.plan_version:
        raise AppException(
            ErrorCode.PLAN_VERSION_CONFLICT,
            f"版本冲突：期望 {expected_version}，当前 {run_row.plan_version}",
        )

    cfg = {"configurable": {"thread_id": thread_id}}
    snapshot = await graph.aget_state(cfg)
    if not snapshot.next or "hitl_approval" not in snapshot.next:
        raise AppException(ErrorCode.VALIDATION_ERROR, "当前会话不处于待审批挂起状态")

    result = await graph.ainvoke(
        Command(resume={"approved": approved, "feedback": feedback}),
        config=cfg,
    )

    new_version, active_plan = await activate_approved_plan(
        session,
        thread_id=thread_id,
        user_id=user_id,
        expected_version=expected_version,
        approved=approved,
        state_values=result,
    )
    await session.commit()

    last_msg = result["messages"][-1].content if result.get("messages") else "处理完成"
    return PlanApproveResult(
        thread_id=thread_id,
        plan_id=active_plan.id if active_plan else None,
        approved=approved,
        plan_version=new_version,
        workout_plan=result.get("workout_plan"),
        diet_plan=result.get("diet_plan"),
        message=str(last_msg),
    )
