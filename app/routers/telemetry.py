import hmac
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.adaptive_loops import (
    build_daily_autoregulation_graph,
    build_weekly_adaptation_graph,
)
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
from app.core.database import get_db_session
from app.core.models import ActivePlan, BiometricLog
from app.core.proactive import run_proactive_heartbeat
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_recent_biometric_logs,
    get_recent_diet_logs,
    get_recent_workout_logs,
    get_user_profile,
    has_completed_workout_on_date,
    list_coach_memories,
    resolve_local_date,
    resolve_user_by_webhook_token,
    rotate_webhook_token,
    update_active_plan_with_optimistic_lock,
    upsert_biometric_log,
    upsert_workout_log,
)
from app.schemas.fitness import ConfidenceLevel, GoalPolicy, UserProfile, WorkoutPlan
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
from app.tools.metabolism import build_goal_policy

router = APIRouter(prefix="/api/v1", tags=["telemetry"])

_daily_graph = build_daily_autoregulation_graph()
_weekly_graph = build_weekly_adaptation_graph()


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


def _count_consecutive_red_days(recent_bios: list[BiometricLog], today: date) -> int:
    """统计截止昨日连续处于红灯区（readiness_score < 50）的天数。"""
    scores_by_date: dict[date, int] = {}
    for row in recent_bios:
        if row.local_date < today and row.readiness_score is not None:
            prev = scores_by_date.get(row.local_date)
            scores_by_date[row.local_date] = (
                min(prev, row.readiness_score) if prev is not None else row.readiness_score
            )

    streak = 0
    cursor = today - timedelta(days=1)
    while cursor in scores_by_date and scores_by_date[cursor] < 50:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def _serialize_biometrics(rows: list[BiometricLog]) -> list[dict[str, Any]]:
    return [
        {
            "local_date": row.local_date,
            "hrv": float(row.hrv) if row.hrv is not None else None,
            "rhr": row.rhr,
            "sleep_hours": float(row.sleep_hours) if row.sleep_hours is not None else None,
            "weight_kg": float(row.weight_kg) if row.weight_kg is not None else None,
            "readiness_score": row.readiness_score,
        }
        for row in rows
    ]


def _resolve_goal_policy(active_plan: ActivePlan, profile: UserProfile) -> GoalPolicy:
    if active_plan.goal_policy:
        try:
            return GoalPolicy.model_validate(active_plan.goal_policy)
        except ValidationError:
            pass
    policy, _ = build_goal_policy(profile)
    return policy


async def _run_daily_adapt_pipeline(
    session: AsyncSession,
    *,
    user_id: str,
    is_sandbox: bool,
    bio: BiometricInput,
) -> DailyAdaptResult:
    """公共日级体征处理管线：安全前置 → 准备度评估与日级调课 → 体征入库 → 乐观锁更新计划。"""
    await ensure_user(session, user_id, is_sandbox=is_sandbox)
    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)

    tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
    local_date = resolve_local_date(tz_name, bio.local_date)
    today_day_index = local_date.isoweekday()

    recent_bios = await get_recent_biometric_logs(session, user_id, end_date=local_date, days=14)
    recent_workouts = await get_recent_workout_logs(session, user_id, end_date=local_date, days=14)
    already_completed = await has_completed_workout_on_date(session, user_id, local_date)

    previous_readiness_score: int | None = None
    for row in recent_bios:
        if row.local_date == local_date and row.readiness_score is not None:
            previous_readiness_score = row.readiness_score

    prev_workout_rpe: int | None = None
    for wlog in reversed(recent_workouts):
        if wlog.local_date < local_date and wlog.rpe_score is not None:
            prev_workout_rpe = wlog.rpe_score
            break

    active_workout_plan = (
        WorkoutPlan.model_validate(active_plan.workout_plan)
        if (active_plan is not None and active_plan.workout_plan)
        else None
    )

    graph_out = await _daily_graph.ainvoke(
        {
            "local_date": local_date,
            "today_day_index": today_day_index,
            "today_input": bio.model_copy(update={"local_date": local_date}),
            "user_profile": profile,
            "active_workout_plan": active_workout_plan,
            "history_biometrics": _serialize_biometrics(recent_bios),
            "previous_readiness_score": previous_readiness_score,
            "prev_workout_rpe": prev_workout_rpe,
            "already_completed_today": already_completed,
            "consecutive_red_days": _count_consecutive_red_days(recent_bios, local_date),
        }
    )

    daily_res: DailyAdaptResult = graph_out["result"]
    if daily_res.safety_blocked:
        return daily_res

    await upsert_biometric_log(
        session,
        user_id=user_id,
        local_date=local_date,
        data=bio.model_copy(update={"local_date": local_date}),
        readiness_score=daily_res.readiness.score if daily_res.readiness is not None else None,
    )

    updated_workout_plan: WorkoutPlan | None = graph_out.get("updated_workout_plan")
    if daily_res.plan_adjusted and updated_workout_plan is not None and active_plan is not None:
        new_version = await update_active_plan_with_optimistic_lock(
            session,
            plan_id=active_plan.id,
            user_id=user_id,
            expected_version=active_plan.plan_version,
            workout_plan=updated_workout_plan.model_dump(mode="json"),
        )
        daily_res = daily_res.model_copy(update={"plan_version": new_version})

    await session.commit()
    return daily_res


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
    profile = await get_user_profile(session, principal.user_id)
    active_plan = await get_active_plan(session, principal.user_id)
    if profile is None or active_plan is None:
        raise AppException(
            ErrorCode.VALIDATION_ERROR,
            "当前缺少用户画像或生效计划，无法执行周级自适应复盘",
        )

    tz_name = profile.timezone or "Asia/Shanghai"
    evaluated_date = resolve_local_date(tz_name, req.local_date)
    goal_policy = _resolve_goal_policy(active_plan, profile)

    diet_plan_dict = active_plan.diet_plan or {}
    current_tdee = (
        float(active_plan.tdee_target)
        if active_plan.tdee_target is not None
        else float(diet_plan_dict.get("target_calories", 2000.0))
    )
    bmr = float(active_plan.bmr) if active_plan.bmr is not None else 1500.0

    if req.history_days is not None:
        history_days = req.history_days
    elif active_plan.created_at is not None:
        created_utc = (
            active_plan.created_at.replace(tzinfo=UTC)
            if active_plan.created_at.tzinfo is None
            else active_plan.created_at.astimezone(UTC)
        )
        history_days = max(1, (datetime.now(UTC) - created_utc).days + 1)
    else:
        history_days = 1

    bio_rows = await get_recent_biometric_logs(
        session, principal.user_id, end_date=evaluated_date, days=21
    )
    diet_rows = await get_recent_diet_logs(
        session, principal.user_id, end_date=evaluated_date, days=14
    )
    workout_rows = await get_recent_workout_logs(
        session, principal.user_id, end_date=evaluated_date, days=14
    )

    graph_out = await _weekly_graph.ainvoke(
        {
            "evaluated_date": evaluated_date,
            "user_profile": profile,
            "goal_policy": goal_policy,
            "current_tdee_target": current_tdee,
            "bmr": bmr,
            "history_days": history_days,
            "biometric_logs": _serialize_biometrics(bio_rows),
            "diet_logs": [
                {
                    "local_date": row.local_date,
                    "logging_precision": row.logging_precision,
                    "calories": float(row.calories),
                }
                for row in diet_rows
            ],
            "workout_logs": [
                {
                    "local_date": row.local_date,
                    "status": row.status,
                    "rpe_score": row.rpe_score,
                    "sets_detail": row.sets_detail,
                }
                for row in workout_rows
            ],
            "consecutive_deficit_weeks": req.consecutive_deficit_weeks,
        }
    )

    result: WeeklyAdaptResult = graph_out["result"]
    if req.apply_update and result.tdee_adjusted and result.new_tdee_target is not None:
        updated_diet_plan: dict[str, Any] | None = None
        if active_plan.diet_plan:
            updated_diet_plan = dict(active_plan.diet_plan)
            updated_diet_plan["target_calories"] = result.new_tdee_target
        await update_active_plan_with_optimistic_lock(
            session,
            plan_id=active_plan.id,
            user_id=principal.user_id,
            expected_version=active_plan.plan_version,
            diet_plan=updated_diet_plan,
            tdee_target=result.new_tdee_target,
        )
        await session.commit()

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

    async def _notify_via_feishu(uid: str, event_type: str, message: str) -> None:
        assert adapter is not None
        open_id = (
            uid.removeprefix("feishu_")
            if uid.startswith("feishu_")
            else settings.feishu_owner_open_id.strip()
        )
        if open_id:
            await adapter.send_card(open_id, build_proactive_card(event_type, message))

    req = body or HeartbeatRequest()
    return await run_proactive_heartbeat(
        session,
        now_utc=req.now_utc,
        user_ids=req.user_ids,
        notify_fn=_notify_via_feishu if adapter is not None else None,
    )
