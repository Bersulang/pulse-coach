import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field

from app.agent.graphs import build_plan_generation_graph
from app.common.exceptions import AppException, ErrorCode
from app.common.security import (
    ByokCredentials,
    RequestPrincipal,
    assert_resource_owner,
    parse_byok_headers,
    resolve_principal,
)
from app.schemas.fitness import DietPlan, UserProfile, WorkoutPlan

router = APIRouter(prefix="/api/v1", tags=["plans"])

# Phase 1 内存单实例编排图与会话注册表（Phase 3 接入 PG Checkpointer 时仅替换此处工厂）
_plan_graph = build_plan_generation_graph()


@dataclass
class _ThreadRun:
    """单个 thread_id 的后台执行态与可重放事件缓冲（与 SSE 生命周期解耦）。"""

    thread_id: str
    owner_user_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    running: bool = False
    plan_version: int = 0
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task[None] | None = None


_thread_runs: dict[str, _ThreadRun] = {}


class PlanGenerateRequest(BaseModel):
    """发起或续写主规划编排请求体。"""

    thread_id: str | None = Field(default=None, description="留空自动分配；多轮补齐时回传原 ID")
    message: str = Field(default="", description="用户自然语言描述或补齐回复")
    user_profile: UserProfile | None = Field(default=None, description="可选结构化表单画像")


class PlanApproveRequest(BaseModel):
    """HITL 挂起审批确认请求体。"""

    approved: bool = True
    feedback: str = ""
    expected_version: int = Field(default=0, ge=0, description="乐观锁期望版本号")


class ThreadStateResponse(BaseModel):
    """移动端断线恢复与快照查询响应体。"""

    thread_id: str
    status: Literal["running", "needs_input", "safety_blocked", "awaiting_approval", "completed"]
    plan_version: int
    is_fallback: bool = False
    missing_tier1_fields: list[str] = Field(default_factory=list)
    safety_message: str | None = None
    policy_warnings: list[str] = Field(default_factory=list)
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None
    events_count: int = 0


class PlanApproveResponse(BaseModel):
    """审批恢复并生效后的响应体。"""

    thread_id: str
    approved: bool
    plan_version: int
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None
    message: str


def _make_envelope(
    thread_id: str,
    event_type: str,
    node: str,
    payload: dict[str, Any],
    seq: int,
) -> dict[str, Any]:
    return {
        "event_id": f"evt_{seq:03d}",
        "thread_id": thread_id,
        "type": event_type,
        "node": node,
        "payload": payload,
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


async def _publish(run: _ThreadRun, event_type: str, node: str, payload: dict[str, Any]) -> None:
    async with run.condition:
        evt = _make_envelope(run.thread_id, event_type, node, payload, len(run.events) + 1)
        run.events.append(evt)
        run.condition.notify_all()


def _build_graph_config(
    thread_id: str,
    principal: RequestPrincipal,
    byok: ByokCredentials,
) -> dict[str, Any]:
    configurable: dict[str, Any] = {
        "thread_id": thread_id,
        # 匿名沙盒强制走 Mock 切面，防止消耗服务端真实 LLM 额度
        "use_mock": principal.is_sandbox,
    }
    if not principal.is_sandbox and byok.api_key is not None:
        configurable["byok_api_key"] = byok.api_key.get_secret_value()
        configurable["byok_base_url"] = byok.base_url
        configurable["byok_model"] = byok.model
    return {"configurable": configurable}


async def _run_graph_detached(
    run: _ThreadRun,
    graph_input: dict[str, Any],
    graph_config: dict[str, Any],
) -> None:
    """在独立后台 Task 中推进 LangGraph：客户端 SSE 断流绝不取消编排执行。"""
    try:
        async for chunk in _plan_graph.astream(graph_input, config=graph_config):
            for node_name, delta in chunk.items():
                if node_name == "__interrupt__":
                    await _publish(
                        run,
                        "hitl_interrupt",
                        "hitl_approval",
                        {"message": "方案已生成，请核对并确认生效"},
                    )
                    continue

                if isinstance(delta, dict):
                    if delta.get("safety_blocked"):
                        await _publish(
                            run,
                            "safety_blocked",
                            node_name,
                            {"message": delta.get("safety_message") or "触发医疗安全熔断"},
                        )
                    elif node_name == "head_coach_validator" and delta.get("validation_errors"):
                        errs = delta["validation_errors"]
                        await _publish(
                            run,
                            "validation_retry",
                            node_name,
                            {
                                "retry_count": delta.get("retry_count", 0),
                                "issues": [e.model_dump() for e in errs],
                            },
                        )
                    elif node_name == "safe_fallback":
                        await _publish(
                            run,
                            "fallback",
                            node_name,
                            {"message": "重试次数耗尽，已切换至确定性安全兜底模板"},
                        )
                    else:
                        await _publish(run, "node_end", node_name, {"status": "ok"})

        await _publish(run, "done", "graph", {"status": "finished"})
    except AppException as exc:
        await _publish(
            run,
            "error",
            "graph",
            {"code": exc.error.code, "message": exc.error.message, "detail": exc.detail},
        )
    except Exception as exc:
        await _publish(
            run,
            "error",
            "graph",
            {"code": ErrorCode.INTERNAL_ERROR.code, "message": str(exc)},
        )
    finally:
        async with run.condition:
            run.running = False
            run.condition.notify_all()


@router.post("/plans/generate")
async def generate_plan_stream(
    body: PlanGenerateRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
) -> StreamingResponse:
    """发起（或续写）主规划生成，通过解耦式 SSE 实时推送节点事件信封。"""
    thread_id = body.thread_id or f"thr_{uuid4().hex[:12]}"
    existing = _thread_runs.get(thread_id)
    if existing is not None:
        assert_resource_owner(existing.owner_user_id, principal)
        run = existing
    else:
        run = _ThreadRun(thread_id=thread_id, owner_user_id=principal.user_id)
        _thread_runs[thread_id] = run

    graph_input: dict[str, Any] = {"user_id": principal.user_id}
    if body.message.strip():
        graph_input["messages"] = [HumanMessage(content=body.message.strip())]
    if body.user_profile is not None:
        graph_input["user_profile"] = body.user_profile

    graph_config = _build_graph_config(thread_id, principal, byok)

    start_cursor = len(run.events)
    if not run.running:
        run.running = True
        run.task = asyncio.create_task(_run_graph_detached(run, graph_input, graph_config))

    async def _sse_subscriber():
        cursor = start_cursor
        while True:
            async with run.condition:
                while cursor >= len(run.events) and run.running:
                    await run.condition.wait()
                batch = run.events[cursor:]
                cursor = len(run.events)
                is_still_running = run.running

            for evt in batch:
                yield f"id: {evt['event_id']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"

            if not is_still_running and cursor >= len(run.events):
                break

    return StreamingResponse(
        _sse_subscriber(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Thread-Id": thread_id,
        },
    )


@router.get("/agent/threads/{thread_id}/state", response_model=ThreadStateResponse)
async def get_thread_state(
    thread_id: str,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
) -> ThreadStateResponse:
    """移动端 SSE 断线恢复与 Checkpointer 最新状态快照接口（强制防 IDOR 校验）。"""
    run = _thread_runs.get(thread_id)
    if run is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, f"未找到会话 {thread_id}")
    assert_resource_owner(run.owner_user_id, principal)

    snapshot = await _plan_graph.aget_state({"configurable": {"thread_id": thread_id}})
    values: dict[str, Any] = snapshot.values or {}

    if run.running:
        status: Literal[
            "running", "needs_input", "safety_blocked", "awaiting_approval", "completed"
        ] = "running"
    elif values.get("safety_blocked"):
        status = "safety_blocked"
    elif snapshot.next and "hitl_approval" in snapshot.next:
        status = "awaiting_approval"
    elif values.get("missing_tier1_fields"):
        status = "needs_input"
    else:
        status = "completed"

    return ThreadStateResponse(
        thread_id=thread_id,
        status=status,
        plan_version=run.plan_version,
        is_fallback=bool(values.get("is_fallback", False)),
        missing_tier1_fields=list(values.get("missing_tier1_fields", [])),
        safety_message=values.get("safety_message"),
        policy_warnings=list(values.get("policy_warnings", [])),
        workout_plan=values.get("workout_plan"),
        diet_plan=values.get("diet_plan"),
        events_count=len(run.events),
    )


@router.post("/agent/threads/{thread_id}/approve", response_model=PlanApproveResponse)
async def approve_plan(
    thread_id: str,
    body: PlanApproveRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
) -> PlanApproveResponse:
    """HITL 断点恢复接口：校验归属权与 plan_version 乐观锁后执行 Command(resume)。"""
    run = _thread_runs.get(thread_id)
    if run is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, f"未找到会话 {thread_id}")
    assert_resource_owner(run.owner_user_id, principal)

    if body.expected_version != run.plan_version:
        raise AppException(
            ErrorCode.PLAN_VERSION_CONFLICT,
            f"版本冲突：期望 {body.expected_version}，当前 {run.plan_version}",
        )

    cfg = {"configurable": {"thread_id": thread_id, "use_mock": principal.is_sandbox}}
    snapshot = await _plan_graph.aget_state(cfg)
    if not snapshot.next or "hitl_approval" not in snapshot.next:
        raise AppException(ErrorCode.VALIDATION_ERROR, "当前会话不处于待审批挂起状态")

    result = await _plan_graph.ainvoke(
        Command(resume={"approved": body.approved, "feedback": body.feedback}),
        config=cfg,
    )
    if body.approved:
        run.plan_version += 1

    last_msg = result["messages"][-1].content if result.get("messages") else "处理完成"
    return PlanApproveResponse(
        thread_id=thread_id,
        approved=body.approved,
        plan_version=run.plan_version,
        workout_plan=result.get("workout_plan"),
        diet_plan=result.get("diet_plan"),
        message=str(last_msg),
    )
