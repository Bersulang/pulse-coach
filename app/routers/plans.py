import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs import build_plan_generation_graph
from app.common.exceptions import AppException, ErrorCode
from app.common.security import (
    ByokCredentials,
    RequestPrincipal,
    assert_resource_owner,
    parse_byok_headers,
    resolve_principal,
)
from app.core.database import AsyncSessionLocal, get_db_session
from app.core.repository import (
    activate_approved_plan,
    get_active_plan,
    get_or_create_thread_run,
    get_thread_run,
    update_thread_run_status,
)
from app.schemas.fitness import DietPlan, UserProfile, WorkoutPlan

router = APIRouter(prefix="/api/v1", tags=["plans"])

# 无 lifespan 场景（如独立单测）的兜底内存图；正常启动均使用 app.state.plan_graph (PG Checkpointer)
_fallback_graph = build_plan_generation_graph()


@dataclass
class _LiveStreamChannel:
    """仅用于进行中 SSE 推送的临时内存广播通道；持久状态完全由 PostgreSQL 托管。"""

    thread_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    running: bool = False
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task[None] | None = None


_live_streams: dict[str, _LiveStreamChannel] = {}


def _get_graph(request: Request) -> Any:
    return getattr(request.app.state, "plan_graph", _fallback_graph)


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
    """移动端断线恢复与快照查询响应体（重启服务后依然可从 PG 恢复）。"""

    thread_id: str
    status: Literal[
        "running", "needs_input", "safety_blocked", "awaiting_approval", "completed", "expired"
    ]
    plan_version: int
    is_fallback: bool = False
    missing_tier1_fields: list[str] = Field(default_factory=list)
    safety_message: str | None = None
    policy_warnings: list[str] = Field(default_factory=list)
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None


class PlanApproveResponse(BaseModel):
    """审批恢复并原子落库生效后的响应体。"""

    thread_id: str
    plan_id: str | None = None
    approved: bool
    plan_version: int
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None
    message: str


class ActivePlanResponse(BaseModel):
    """直接从 PostgreSQL SSOT 读取的当前生效计划。"""

    plan_id: str
    thread_id: str
    plan_version: int
    is_fallback: bool
    bmr: float | None = None
    tdee_target: float | None = None
    workout_plan: WorkoutPlan
    diet_plan: DietPlan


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


async def _publish(
    channel: _LiveStreamChannel,
    event_type: str,
    node: str,
    payload: dict[str, Any],
) -> None:
    async with channel.condition:
        evt = _make_envelope(channel.thread_id, event_type, node, payload, len(channel.events) + 1)
        channel.events.append(evt)
        channel.condition.notify_all()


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


async def _persist_terminal_status(thread_id: str, status: str) -> None:
    async with AsyncSessionLocal() as session:
        await update_thread_run_status(session, thread_id, status)
        await session.commit()


async def _run_graph_detached(
    graph: Any,
    channel: _LiveStreamChannel,
    graph_input: dict[str, Any],
    graph_config: dict[str, Any],
) -> None:
    """在独立后台 Task 中推进 LangGraph：客户端 SSE 断流绝不取消编排执行。"""
    final_status = "completed"
    try:
        async for chunk in graph.astream(graph_input, config=graph_config):
            for node_name, delta in chunk.items():
                if node_name == "__interrupt__":
                    final_status = "awaiting_approval"
                    await _publish(
                        channel,
                        "hitl_interrupt",
                        "hitl_approval",
                        {"message": "方案已生成，请核对并确认生效"},
                    )
                    continue

                if isinstance(delta, dict):
                    if delta.get("safety_blocked"):
                        final_status = "safety_blocked"
                        await _publish(
                            channel,
                            "safety_blocked",
                            node_name,
                            {"message": delta.get("safety_message") or "触发医疗安全熔断"},
                        )
                    elif delta.get("missing_tier1_fields"):
                        final_status = "needs_input"
                        await _publish(
                            channel,
                            "node_end",
                            node_name,
                            {"missing_tier1_fields": delta["missing_tier1_fields"]},
                        )
                    elif node_name == "head_coach_validator" and delta.get("validation_errors"):
                        errs = delta["validation_errors"]
                        await _publish(
                            channel,
                            "validation_retry",
                            node_name,
                            {
                                "retry_count": delta.get("retry_count", 0),
                                "issues": [e.model_dump() for e in errs],
                            },
                        )
                    elif node_name == "safe_fallback":
                        await _publish(
                            channel,
                            "fallback",
                            node_name,
                            {"message": "重试次数耗尽，已切换至确定性安全兜底模板"},
                        )
                    else:
                        await _publish(channel, "node_end", node_name, {"status": "ok"})

        await _persist_terminal_status(channel.thread_id, final_status)
        await _publish(channel, "done", "graph", {"status": final_status})
    except AppException as exc:
        await _publish(
            channel,
            "error",
            "graph",
            {"code": exc.error.code, "message": exc.error.message, "detail": exc.detail},
        )
    except Exception as exc:
        await _publish(
            channel,
            "error",
            "graph",
            {"code": ErrorCode.INTERNAL_ERROR.code, "message": str(exc)},
        )
    finally:
        async with channel.condition:
            channel.running = False
            channel.condition.notify_all()


@router.post("/plans/generate")
async def generate_plan_stream(
    request: Request,
    body: PlanGenerateRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> StreamingResponse:
    """发起（或续写）主规划生成，持久化会话元数据并通过解耦式 SSE 推送事件流。"""
    thread_id = body.thread_id or f"thr_{uuid4().hex[:12]}"
    run_row = await get_or_create_thread_run(
        session,
        thread_id=thread_id,
        owner_user_id=principal.user_id,
        is_sandbox=principal.is_sandbox,
    )
    assert_resource_owner(run_row.owner_user_id, principal)
    await update_thread_run_status(session, thread_id, "running")
    await session.commit()

    channel = _live_streams.setdefault(thread_id, _LiveStreamChannel(thread_id=thread_id))

    graph_input: dict[str, Any] = {"user_id": principal.user_id}
    if body.message.strip():
        graph_input["messages"] = [HumanMessage(content=body.message.strip())]
    if body.user_profile is not None:
        graph_input["user_profile"] = body.user_profile

    graph = _get_graph(request)
    graph_config = _build_graph_config(thread_id, principal, byok)

    start_cursor = len(channel.events)
    if not channel.running:
        channel.running = True
        channel.task = asyncio.create_task(
            _run_graph_detached(graph, channel, graph_input, graph_config)
        )

    async def _sse_subscriber():
        cursor = start_cursor
        while True:
            async with channel.condition:
                while cursor >= len(channel.events) and channel.running:
                    await channel.condition.wait()
                batch = channel.events[cursor:]
                cursor = len(channel.events)
                is_still_running = channel.running

            for evt in batch:
                yield f"id: {evt['event_id']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"

            if not is_still_running and cursor >= len(channel.events):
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
    request: Request,
    thread_id: str,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ThreadStateResponse:
    """断线恢复与 Checkpointer 状态快照接口（完全基于 PostgreSQL，重启零丢失）。"""
    run_row = await get_thread_run(session, thread_id)
    if run_row is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, f"未找到会话 {thread_id}")
    assert_resource_owner(run_row.owner_user_id, principal)

    if run_row.expires_at < datetime.now(UTC):
        return ThreadStateResponse(
            thread_id=thread_id,
            status="expired",
            plan_version=run_row.plan_version,
        )

    graph = _get_graph(request)
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    values: dict[str, Any] = snapshot.values or {}

    channel = _live_streams.get(thread_id)
    if channel is not None and channel.running:
        status: Literal[
            "running", "needs_input", "safety_blocked", "awaiting_approval", "completed", "expired"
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
        plan_version=run_row.plan_version,
        is_fallback=bool(values.get("is_fallback", False)),
        missing_tier1_fields=list(values.get("missing_tier1_fields", [])),
        safety_message=values.get("safety_message"),
        policy_warnings=list(values.get("policy_warnings", [])),
        workout_plan=values.get("workout_plan"),
        diet_plan=values.get("diet_plan"),
    )


@router.post("/agent/threads/{thread_id}/approve", response_model=PlanApproveResponse)
async def approve_plan(
    request: Request,
    thread_id: str,
    body: PlanApproveRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PlanApproveResponse:
    """HITL 断点恢复接口：乐观锁校验 → Command(resume) → 原子写入 PostgreSQL SSOT。"""
    run_row = await get_thread_run(session, thread_id)
    if run_row is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, f"未找到会话 {thread_id}")
    assert_resource_owner(run_row.owner_user_id, principal)

    if body.expected_version != run_row.plan_version:
        raise AppException(
            ErrorCode.PLAN_VERSION_CONFLICT,
            f"版本冲突：期望 {body.expected_version}，当前 {run_row.plan_version}",
        )

    graph = _get_graph(request)
    cfg = {"configurable": {"thread_id": thread_id, "use_mock": principal.is_sandbox}}
    snapshot = await graph.aget_state(cfg)
    if not snapshot.next or "hitl_approval" not in snapshot.next:
        raise AppException(ErrorCode.VALIDATION_ERROR, "当前会话不处于待审批挂起状态")

    result = await graph.ainvoke(
        Command(resume={"approved": body.approved, "feedback": body.feedback}),
        config=cfg,
    )

    new_version, active_plan = await activate_approved_plan(
        session,
        thread_id=thread_id,
        user_id=principal.user_id,
        expected_version=body.expected_version,
        approved=body.approved,
        state_values=result,
    )
    await session.commit()

    last_msg = result["messages"][-1].content if result.get("messages") else "处理完成"
    return PlanApproveResponse(
        thread_id=thread_id,
        plan_id=active_plan.id if active_plan else None,
        approved=body.approved,
        plan_version=new_version,
        workout_plan=result.get("workout_plan"),
        diet_plan=result.get("diet_plan"),
        message=str(last_msg),
    )


@router.get("/plans/active", response_model=ActivePlanResponse)
async def fetch_active_plan(
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ActivePlanResponse:
    """从 PostgreSQL SSOT 直接读取当前生效计划（日历与跟练播放器主数据源）。"""
    plan = await get_active_plan(session, principal.user_id)
    if plan is None:
        raise AppException(ErrorCode.VALIDATION_ERROR, "当前尚无生效计划，请先生成并确认方案")

    return ActivePlanResponse(
        plan_id=plan.id,
        thread_id=plan.thread_id,
        plan_version=plan.plan_version,
        is_fallback=plan.is_fallback,
        bmr=float(plan.bmr) if plan.bmr is not None else None,
        tdee_target=float(plan.tdee_target) if plan.tdee_target is not None else None,
        workout_plan=WorkoutPlan.model_validate(plan.workout_plan),
        diet_plan=DietPlan.model_validate(plan.diet_plan),
    )
