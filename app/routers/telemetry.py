import hmac
from datetime import date, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import CoachReply, handle_coach_message
from app.channels.feishu import FeishuChannelAdapter, build_proactive_card
from app.common.exceptions import AppException, ErrorCode
from app.common.security import (
    ByokCredentials,
    RequestPrincipal,
    parse_byok_headers,
    resolve_principal,
)
from app.core.config import settings
from app.core.daily_adapt import run_daily_adapt_service
from app.core.database import get_db_session
from app.core.proactive import run_proactive_heartbeat
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_user_profile,
    list_coach_memories,
    resolve_local_date,
    resolve_user_by_webhook_token,
    rotate_webhook_token,
    upsert_workout_log,
)
from app.core.weekly_adapt import run_weekly_adapt_service
from app.schemas.fitness import ConfidenceLevel
from app.schemas.telemetry import (
    BiometricInput,
    CoachMemoryItem,
    DailyAdaptResult,
    HeartbeatResult,
    MemoryCategory,
    WebhookTokenResponse,
    WeeklyAdaptResult,
    WorkoutCheckInRequest,
    WorkoutCheckInResponse,
    WorkoutLogStatus,
)

router = APIRouter(prefix="/api/v1", tags=["telemetry"])


class WeeklyAdaptRequest(BaseModel):
    """周级自适应复盘请求体。"""

    local_date: date | None = None
    history_days: int | None = Field(default=None, ge=1)
    consecutive_deficit_weeks: int = Field(default=0, ge=0)
    apply_update: bool = False


class ChatMessageRequest(BaseModel):
    """统一单聊天窗口文本消息请求体。"""

    text: str = ""


class HeartbeatRequest(BaseModel):
    """主动式心跳定时任务请求体（支持指定评估时间与目标用户列表以便灰度与测试）。"""

    now_utc: datetime | None = None
    user_ids: list[str] | None = None


async def _run_daily_adapt_pipeline(
    session: AsyncSession,
    *,
    user_id: str,
    is_sandbox: bool,
    bio: BiometricInput,
) -> DailyAdaptResult:
    """公共日级体征处理管线：委托统一 run_daily_adapt_service，仅写当日覆盖不污染周模板。"""
    return await run_daily_adapt_service(
        session,
        user_id=user_id,
        is_sandbox=is_sandbox,
        bio=bio,
        override_source="readiness_auto",
    )


@router.post("/telemetry/webhook-token/rotate", response_model=WebhookTokenResponse)
async def rotate_user_webhook_token(
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> WebhookTokenResponse:
    """轮换独立 Webhook Token（明文仅本次返回，库内仅存 SHA-256 哈希）。"""
    token = await rotate_webhook_token(
        session,
        principal.user_id,
        is_sandbox=principal.is_sandbox,
    )
    await session.commit()
    return WebhookTokenResponse(
        webhook_token=token,
        note="请立即妥善保存此令牌（仅展示一次），再次轮换将使旧令牌立即失效。",
    )


@router.post("/telemetry/webhook/biometrics", response_model=DailyAdaptResult)
async def push_biometrics_webhook(
    body: BiometricInput,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    x_webhook_token: Annotated[str | None, Header()] = None,
) -> DailyAdaptResult:
    """iPhone 快捷指令 / 外部设备体征上报 Webhook（仅通过 X-Webhook-Token 鉴权）。"""
    user = await resolve_user_by_webhook_token(session, x_webhook_token or "")
    if user is None:
        raise AppException(ErrorCode.UNAUTHORIZED, "无效的 Webhook Token")

    return await _run_daily_adapt_pipeline(
        session,
        user_id=user.id,
        is_sandbox=user.is_sandbox,
        bio=body,
    )


@router.post("/telemetry/daily-adapt", response_model=DailyAdaptResult)
async def run_daily_adapt(
    body: BiometricInput,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DailyAdaptResult:
    """手动打卡 / Mock 面板触发的日级恢复评估与动态调课接口。"""
    return await _run_daily_adapt_pipeline(
        session,
        user_id=principal.user_id,
        is_sandbox=principal.is_sandbox,
        bio=body,
    )


@router.post("/telemetry/workout-checkin", response_model=WorkoutCheckInResponse)
async def checkin_workout(
    body: WorkoutCheckInRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> WorkoutCheckInResponse:
    """训练打卡入库接口（同用户、同计划、同日幂等防重回放）。"""
    await ensure_user(session, principal.user_id, is_sandbox=principal.is_sandbox)
    profile = await get_user_profile(session, principal.user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
    local_date = resolve_local_date(tz_name, body.local_date)
    active_plan = await get_active_plan(session, principal.user_id)

    row, is_replay = await upsert_workout_log(
        session,
        user_id=principal.user_id,
        plan_id=active_plan.id if active_plan is not None else None,
        day_index=body.day_index,
        local_date=local_date,
        status=body.status,
        rpe_score=body.rpe_score,
        sets_detail=[item.model_dump(mode="json") for item in body.sets_detail],
    )
    await session.commit()
    return WorkoutCheckInResponse(
        log_id=row.id,
        local_date=row.local_date,
        day_index=row.day_index,
        status=cast(WorkoutLogStatus, row.status),
        rpe_score=row.rpe_score,
        idempotent_replay=is_replay,
    )


@router.post("/telemetry/weekly-adapt", response_model=WeeklyAdaptResult)
async def run_weekly_adapt(
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    body: WeeklyAdaptRequest | None = None,
) -> WeeklyAdaptResult:
    """周级自适应复盘：训练双渐进决策 + 三重抗噪门控 EMA TDEE 校准（可选落库）。"""
    req = body or WeeklyAdaptRequest()
    result, _, _ = await run_weekly_adapt_service(
        session,
        user_id=principal.user_id,
        evaluated_date=req.local_date,
        history_days_override=req.history_days,
        consecutive_deficit_weeks=req.consecutive_deficit_weeks,
        apply_update=req.apply_update,
    )
    return result


@router.get("/telemetry/memories", response_model=list[CoachMemoryItem])
async def get_memories(
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[CoachMemoryItem]:
    """查询用户近期沉淀的教练长期记忆列表。"""
    rows = await list_coach_memories(session, principal.user_id)
    return [
        CoachMemoryItem(
            id=row.id,
            category=cast(MemoryCategory, row.category),
            content=row.content,
            confidence=cast(ConfidenceLevel, row.confidence),
        )
        for row in rows
    ]


@router.post("/chat/message", response_model=CoachReply)
async def send_chat_message(
    body: ChatMessageRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CoachReply:
    """统一单聊天窗口文本消息入口（兼容 Web 对话流与飞书一致语义）。"""
    return await handle_coach_message(
        session,
        user_id=principal.user_id,
        text=body.text,
        is_sandbox=principal.is_sandbox,
        byok=byok,
    )


@router.post("/cron/heartbeat", response_model=HeartbeatResult)
async def trigger_proactive_heartbeat(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    x_cron_secret: Annotated[str | None, Header()] = None,
    body: HeartbeatRequest | None = None,
) -> HeartbeatResult:
    """主动式心跳定时任务触发端点（严格校验非空 X-Cron-Secret，已挂载飞书时自动推卡片）。"""
    expected_secret = settings.cron_secret.get_secret_value()
    if not expected_secret or not hmac.compare_digest(x_cron_secret or "", expected_secret):
        raise AppException(ErrorCode.UNAUTHORIZED, "无效的 Cron 密钥")

    adapter: FeishuChannelAdapter | None = getattr(request.app.state, "feishu_adapter", None)

    async def _notify_via_feishu(
        uid: str,
        event_type: str,
        message: str,
        payload: dict[str, Any],
    ) -> str | None:
        assert adapter is not None
        open_id = (
            uid.removeprefix("feishu_")
            if uid.startswith("feishu_")
            else settings.feishu_owner_open_id.strip()
        )
        if not open_id:
            return None
        return await adapter.send_card(
            open_id,
            build_proactive_card(event_type, message, payload=payload),
        )

    req = body or HeartbeatRequest()
    docs_projector = getattr(request.app.state, "docs_projector", None)
    return await run_proactive_heartbeat(
        session,
        now_utc=req.now_utc,
        user_ids=req.user_ids,
        notify_fn=_notify_via_feishu if adapter is not None else None,
        docs_projector=docs_projector,
    )
