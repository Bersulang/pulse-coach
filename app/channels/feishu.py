import asyncio
import json
import logging
import re
import threading
import time
from datetime import date
from typing import Any

from app.agent.graphs import build_plan_generation_graph
from app.agent.orchestrator import CoachReply, handle_coach_message
from app.agent.plan_session import (
    approve_plan_session,
    build_plan_graph_config,
    run_plan_session,
)
from app.channels.base import CoachCard, QuickAction
from app.channels.feishu_daily import (
    append_reschedule_to_readiness_card,
    build_evening_check_card,
    build_morning_checkin_card,
    build_voice_guidance_card,
    build_weekly_review_card,
    format_daily_workout_summary,
    parse_evening_rpe_form,
    parse_morning_checkin_form,
)
from app.channels.feishu_onboarding import (
    MAX_REVISION_ROUNDS,
    build_meal_guide_card,
    build_onboarding_form_card,
    build_parq_card,
    build_plan_approved_card,
    build_plan_failed_card,
    build_plan_preview_card,
    build_plan_progress_card,
    build_today_workout_card,
    is_explicit_rebuild_text,
    parse_onboarding_form,
    parse_parq_form,
)
from app.common.exceptions import AppException, ErrorCode
from app.core.daily_adapt import run_daily_adapt_service
from app.core.database import AsyncSessionLocal
from app.core.diet_service import confirm_meal_service
from app.core.repository import (
    claim_idempotency_key,
    enqueue_workbook_readback_day,
    enqueue_workout_status_writeback,
    ensure_user,
    get_active_plan,
    get_daily_session_override,
    get_effective_day,
    get_feishu_workbook,
    get_idempotent_response,
    get_latest_readiness_score_on_date,
    get_latest_weekly_review_summary,
    get_or_create_thread_run,
    get_safety_blocked_day,
    get_thread_run,
    get_user_profile,
    has_completed_workout_on_date,
    list_coach_memories_ranked,
    merge_workout_log,
    resolve_local_date,
    save_idempotent_response,
    update_thread_run_status,
    upsert_daily_session_override,
    upsert_daily_start_time_override,
    upsert_idempotent_response,
    upsert_user_profile,
)
from app.core.weekly_adapt import (
    adopt_weekly_review_service,
    is_weekly_review_actionable,
)
from app.projections.capabilities import clear_capability_unavailable
from app.projections.outbox import enqueue_projection
from app.schemas.diet import MealConfirmRequest, MealEstimatePreview
from app.schemas.fitness import DailyWorkout, DietPlan, UserProfile, WorkoutPlan
from app.schemas.telemetry import OverrideMode
from app.tools.asr import (
    AsrNotConfiguredError,
    is_asr_configured,
    transcribe_audio,
    validate_audio_limits,
)
from app.tools.readiness import compute_daily_override
from app.tools.safety import evaluate_safety_triage

logger = logging.getLogger(__name__)

# 飞书官方表情枚举（用于图片消息瞬时 ACK 反馈，取代占位卡片）
FEISHU_IMAGE_ACK_EMOJI = "EYES"

_FEISHU_MENTION_RE = re.compile(r"@(?:_user_\d+|_all)\s*")

_READINESS_ACTION_LABELS: dict[str, str] = {
    "readiness_keep_plan": "照常练",
    "readiness_accept_deload": "接受降载",
    "readiness_active_recovery": "改主动恢复",
}

_READINESS_ACTION_TO_MODE: dict[str, OverrideMode] = {
    "readiness_keep_plan": "keep",
    "readiness_accept_deload": "deload",
    "readiness_active_recovery": "active_recovery",
}

_STAGE_LABELS: dict[str, str] = {
    "intake": "档案校验",
    "safety_triage": "安全检查",
    "strategy_and_tools": "策略与工具",
    "parallel_planners": "双专家并行",
    "workout_planner": "体能专家制定",
    "dietitian": "营养专家制定",
    "head_coach_validator": "主教练审核",
    "safe_fallback": "安全兜底",
    "hydration": "方案精算汇总",
}


def extract_text_from_feishu_content(raw_content: str) -> str:
    """安全解析飞书消息 JSON 文本内容，并剥离 @_user_N / @_all 提及占位符。"""
    if not raw_content:
        return ""
    text = raw_content
    try:
        parsed = json.loads(raw_content)
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
            text = parsed["text"]
    except json.JSONDecodeError:
        pass

    cleaned = _FEISHU_MENTION_RE.sub("", text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def render_feishu_card(card: CoachCard) -> dict[str, Any]:
    """将通用 CoachCard 渲染为合法的飞书 Card JSON 2.0 载荷（纯函数，零网络依赖）。"""
    if card.body_elements is not None:
        elements: list[dict[str, Any]] = list(card.body_elements)
    else:
        elements = [
            {
                "tag": "markdown",
                "content": card.markdown_body,
            }
        ]
        for action in card.actions:
            if action.url:
                behaviors: list[dict[str, Any]] = [
                    {
                        "type": "open_url",
                        "default_url": action.url,
                    }
                ]
            else:
                behaviors = [
                    {
                        "type": "callback",
                        "value": {"action_id": action.action_id, **action.payload},
                    }
                ]
            elements.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": action.label},
                    "type": action.style,
                    "behaviors": behaviors,
                }
            )

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": card.title},
            "template": card.theme,
        },
        "body": {
            "elements": elements,
        },
    }


def build_processing_card(hint: str = "正在分析中，请稍候...") -> CoachCard:
    """构建 3 秒瞬时 ACK 占位卡片（ADR-13 铁律：先响应后异步 Patch）。"""
    return CoachCard(
        title="Pulse-Coach 正在处理",
        theme="blue",
        markdown_body=hint,
    )


def _diet_preview_quick_actions() -> list[QuickAction]:
    """餐食预览与可重试失败态共用的「确认入账 / 放弃」按钮（仅携带 action_id）。"""
    return [
        QuickAction(
            label="确认入账",
            action_id="diet_confirm_meal",
            style="primary",
            payload={},
        ),
        QuickAction(
            label="放弃",
            action_id="diet_discard_meal",
            style="default",
            payload={},
        ),
    ]


def _readiness_quick_actions(
    local_date: str | None = None,
    *,
    zone: str | None = None,
) -> list[QuickAction]:
    """按准备度分区返回按钮：红灯严禁提供「照常练」，黄灯保留三选一。"""
    base_payload: dict[str, Any] = {"local_date": local_date} if local_date else {}
    if zone == "red":
        return [
            QuickAction(
                label="改主动恢复",
                action_id="readiness_active_recovery",
                style="primary",
                payload=dict(base_payload),
            ),
            QuickAction(
                label="接受降载",
                action_id="readiness_accept_deload",
                style="default",
                payload=dict(base_payload),
            ),
        ]
    return [
        QuickAction(
            label="照常练",
            action_id="readiness_keep_plan",
            style="default",
            payload=dict(base_payload),
        ),
        QuickAction(
            label="接受降载",
            action_id="readiness_accept_deload",
            style="primary",
            payload=dict(base_payload),
        ),
        QuickAction(
            label="改主动恢复",
            action_id="readiness_active_recovery",
            style="danger",
            payload=dict(base_payload),
        ),
    ]


def build_coach_reply_card(
    reply: CoachReply,
    *,
    workbook_url: str | None = None,
) -> CoachCard:
    """将统一单窗口 CoachReply 映射为带语义配色与快捷按钮的 CoachCard。"""
    if reply.intent == "safety_blocked":
        return CoachCard(
            title="医疗安全风险提示",
            theme="red",
            markdown_body=reply.text,
        )

    if reply.card_type == "readiness":
        payload = reply.card_payload
        readiness = payload.get("readiness") if isinstance(payload, dict) else None
        zone = readiness.get("zone") if isinstance(readiness, dict) else None
        score = readiness.get("score") if isinstance(readiness, dict) else None
        level = readiness.get("level") if isinstance(readiness, dict) else None
        local_date = payload.get("local_date") if isinstance(payload, dict) else None
        debounced = bool(payload.get("debounced_no_change")) if isinstance(payload, dict) else False
        already_done = (
            bool(payload.get("already_completed_today")) if isinstance(payload, dict) else False
        )
        raw_adjusted_day = payload.get("adjusted_day") if isinstance(payload, dict) else None
        adjusted_day = (
            DailyWorkout.model_validate(raw_adjusted_day)
            if isinstance(raw_adjusted_day, dict)
            else None
        )

        if payload.get("safety_blocked") or zone == "red":
            theme = "red"
            zone_label = "红灯恢复"
        elif zone == "yellow":
            theme = "orange"
            zone_label = "黄灯降载"
        elif zone == "green":
            theme = "green"
            zone_label = "绿灯良好"
        else:
            theme = "blue"
            zone_label = "状态评估"

        lines: list[str] = []
        if score is not None:
            level_tag = f"Level {level} · " if level else ""
            lines.append(f"**今日准备度：{level_tag}{score} 分（{zone_label}）**")
        if debounced:
            lines.append("状态波动未超阈值，维持今日课表。")
        else:
            lines.append(reply.text)
        if adjusted_day is not None:
            lines.append(format_daily_workout_summary(adjusted_day))

        actions: list[QuickAction] = []
        if zone in ("yellow", "red") and not debounced and not already_done:
            actions.extend(
                _readiness_quick_actions(
                    str(local_date) if local_date else None,
                    zone=zone,
                )
            )
        if workbook_url:
            actions.append(
                QuickAction(
                    label="打开训练本",
                    action_id="open_workbook",
                    style="default",
                    url=workbook_url,
                )
            )
        return CoachCard(
            title=f"今日准备度 · {zone_label}",
            theme=theme,
            markdown_body="\n\n".join(lines),
            actions=actions,
        )

    if reply.card_type == "diet_preview":
        return CoachCard(
            title="餐食热量识别预览",
            theme="blue",
            markdown_body=reply.text,
            actions=_diet_preview_quick_actions(),
        )

    if reply.card_type == "budget":
        status = (
            reply.card_payload.get("budget_status")
            if isinstance(reply.card_payload, dict)
            else None
        )
        if status == "on_track":
            theme = "green"
        elif status in ("exceeded", "exceeded_no_remaining_meals"):
            theme = "orange"
        else:
            theme = "blue"
        return CoachCard(
            title="今日饮食预算",
            theme=theme,
            markdown_body=reply.text,
        )

    if reply.intent == "memory_saved":
        return CoachCard(
            title="长期偏好已记住",
            theme="green",
            markdown_body=reply.text,
        )

    return CoachCard(
        title="Pulse-Coach 私人教练",
        theme="blue",
        markdown_body=reply.text,
    )


def build_proactive_card(
    event_type: str,
    message: str,
    *,
    payload: dict[str, Any] | None = None,
) -> CoachCard:
    """构建主动式心跳关怀推送卡片（支持晨间签到表单、晚间合并打卡卡与周复盘）。"""
    meta = payload or {}
    if event_type == "morning_checkin":
        return build_morning_checkin_card(
            local_date_str=str(meta.get("local_date") or "") or None,
            today_focus=str(meta.get("today_focus") or "") or None,
            reschedule_original_time=str(meta.get("reschedule_original_time") or "") or None,
            reschedule_candidates=meta.get("reschedule_candidates"),
        )
    if event_type == "evening_check":
        return build_evening_check_card(
            need_workout_checkin=bool(meta.get("need_workout_checkin", False)),
            rpe_only_checkin=bool(meta.get("rpe_only_checkin", False)),
            diet_summary=meta.get("diet_summary") or (message if not meta else None),
            today_focus=meta.get("today_focus"),
            local_date_str=str(meta.get("local_date") or ""),
        )
    if event_type == "inactivity_care":
        return CoachCard(
            title="教练暖心问候",
            theme="green",
            markdown_body=message,
        )
    if event_type == "weekly_review":
        if meta and "progression_action" in meta:
            return build_weekly_review_card(meta)
        return CoachCard(
            title="周日复盘 · 训练与营养评估",
            theme="blue",
            markdown_body=message,
        )
    if event_type == "monthly_report":
        doc_url = str(meta.get("doc_url") or "").strip() or None
        card_title = str(meta.get("card_title") or "月度训练与营养月报")
        card_body = str(meta.get("card_body") or message)
        actions = (
            [
                QuickAction(
                    label="打开月报",
                    action_id="open_monthly_report",
                    style="primary",
                    url=doc_url,
                )
            ]
            if doc_url
            else []
        )
        return CoachCard(
            title=card_title,
            theme="blue",
            markdown_body=card_body,
            actions=actions,
        )
    return CoachCard(
        title="Pulse-Coach 主动关怀",
        theme="blue",
        markdown_body=message,
    )


class _FeishuPlanProgressSink:
    """将 PlanProgressSink 映射为飞书进度卡片原地 Patch（≥1s 节流，终态立即刷新）。"""

    def __init__(
        self,
        adapter: "FeishuChannelAdapter",
        *,
        open_id: str,
        thread_id: str,
        progress_card_id: str,
        profile_dump: dict[str, Any],
        revision_count: int,
        revision_feedback: str | None,
        min_interval_seconds: float = 1.0,
    ) -> None:
        self._adapter = adapter
        self._open_id = open_id
        self._thread_id = thread_id
        self._progress_card_id = progress_card_id
        self._profile_dump = profile_dump
        self._revision_count = revision_count
        self._revision_feedback = revision_feedback
        self._min_interval_seconds = min_interval_seconds
        self._last_update_at = 0.0
        self._completed: list[str] = []

    async def _maybe_patch_progress(
        self,
        stage_label: str,
        *,
        note: str | None = None,
    ) -> None:
        now = time.monotonic()
        if self._last_update_at > 0 and (now - self._last_update_at) < self._min_interval_seconds:
            return
        self._last_update_at = now
        card = build_plan_progress_card(
            stage_label,
            completed_stages=list(self._completed),
            note=note,
        )
        await self._adapter._safe_update_card(self._progress_card_id, card)

    async def on_node_start(self, node: str) -> None:
        label = _STAGE_LABELS.get(node, node)
        await self._maybe_patch_progress(label)

    async def on_node_end(self, node: str, payload: dict[str, Any]) -> None:
        label = _STAGE_LABELS.get(node, node)
        if label not in self._completed:
            self._completed.append(label)
        await self._maybe_patch_progress(label)

    async def on_validation_retry(
        self,
        node: str,
        retry_count: int,
        issues: list[dict[str, Any]],
    ) -> None:
        await self._maybe_patch_progress(
            "主教练审核 / 定向重试",
            note=f"发现 {len(issues)} 项约束待优化，正在第 {retry_count} 次定向自愈...",
        )

    async def on_fallback(self, node: str, message: str) -> None:
        if "安全兜底" not in self._completed:
            self._completed.append("安全兜底")
        await self._maybe_patch_progress("安全兜底", note=message)

    async def on_safety_blocked(self, node: str, message: str) -> None:
        async with AsyncSessionLocal() as session:
            draft = (
                await get_idempotent_response(session, f"feishu_onboarding_draft:{self._open_id}")
                or {}
            )
            draft["stage"] = "safety_blocked"
            draft["safety_message"] = message
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_onboarding_draft:{self._open_id}",
                event_type="feishu_onboarding_draft",
                snapshot=draft,
            )
            await session.commit()
        card = CoachCard(title="医疗安全风险提示", theme="red", markdown_body=message)
        await self._adapter._safe_update_card(self._progress_card_id, card)

    async def on_hitl_interrupt(self, node: str, payload: dict[str, Any]) -> None:
        raw_workout = payload.get("workout_plan")
        raw_diet = payload.get("diet_plan")
        policy_warnings = list(payload.get("policy_warnings") or [])
        is_fallback = bool(payload.get("is_fallback", False))

        workout_plan = WorkoutPlan.model_validate(raw_workout) if raw_workout else None
        diet_plan = DietPlan.model_validate(raw_diet) if raw_diet else None
        if workout_plan is None or diet_plan is None:
            graph = self._adapter._get_plan_graph()
            snap = await graph.aget_state({"configurable": {"thread_id": self._thread_id}})
            vals: dict[str, Any] = snap.values or {}
            workout_plan = workout_plan or vals.get("workout_plan")
            diet_plan = diet_plan or vals.get("diet_plan")
            if not policy_warnings:
                policy_warnings = list(vals.get("policy_warnings") or [])
            is_fallback = bool(vals.get("is_fallback", is_fallback))

        preview_meta: dict[str, Any] = {
            "thread_id": self._thread_id,
            "open_id": self._open_id,
            "profile": self._profile_dump,
            "revision_count": self._revision_count,
            "revision_feedback": self._revision_feedback,
            "is_fallback": is_fallback,
            "policy_warnings": policy_warnings,
            "workout_plan": workout_plan.model_dump(mode="json") if workout_plan else None,
            "diet_plan": diet_plan.model_dump(mode="json") if diet_plan else None,
        }
        async with AsyncSessionLocal() as session:
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_plan_preview:{self._progress_card_id}",
                event_type="feishu_plan_preview",
                snapshot=preview_meta,
            )
            draft = (
                await get_idempotent_response(session, f"feishu_onboarding_draft:{self._open_id}")
                or {}
            )
            draft["stage"] = "awaiting_approval"
            draft["latest_thread_id"] = self._thread_id
            draft["latest_preview_message_id"] = self._progress_card_id
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_onboarding_draft:{self._open_id}",
                event_type="feishu_onboarding_draft",
                snapshot=draft,
            )
            await session.commit()

        preview_card = build_plan_preview_card(
            workout_plan=workout_plan,
            diet_plan=diet_plan,
            policy_warnings=policy_warnings,
            is_fallback=is_fallback,
            revision_round=self._revision_count,
        )
        await self._adapter._safe_update_card(self._progress_card_id, preview_card)

    async def on_done(self, final_status: str) -> None:
        return None

    async def on_error(
        self,
        code: int,
        message: str,
        detail: str | None = None,
    ) -> None:
        retry_meta: dict[str, Any] = {
            "thread_id": self._thread_id,
            "open_id": self._open_id,
            "profile": self._profile_dump,
            "revision_count": self._revision_count,
            "revision_feedback": self._revision_feedback,
        }
        async with AsyncSessionLocal() as session:
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_plan_preview:{self._progress_card_id}",
                event_type="feishu_plan_preview",
                snapshot=retry_meta,
            )
            draft = (
                await get_idempotent_response(session, f"feishu_onboarding_draft:{self._open_id}")
                or {}
            )
            draft["stage"] = "failed"
            draft["latest_thread_id"] = self._thread_id
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_onboarding_draft:{self._open_id}",
                event_type="feishu_onboarding_draft",
                snapshot=draft,
            )
            await session.commit()

        failed_card = build_plan_failed_card(message)
        await self._adapter._safe_update_card(self._progress_card_id, failed_card)


class FeishuChannelAdapter:
    """飞书渠道适配器：全异步封装 lark-oapi 同步 SDK，遵循 3 秒瞬时 ACK 铁律。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        owner_open_id: str = "",
        is_sandbox: bool = False,
        plan_graph: Any | None = None,
        workbook_projector: Any | None = None,
        calendar_projector: Any | None = None,
    ) -> None:
        import lark_oapi as lark

        self.app_id = app_id
        self._app_secret = app_secret
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self._plan_graph = plan_graph
        self._workbook_projector = workbook_projector
        self._calendar_projector = calendar_projector
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def set_workbook_projector(self, projector: Any | None) -> None:
        """注入训练本投影器（供「练完了」与「同步训练记录」菜单立即执行回读）。"""
        self._workbook_projector = projector

    def set_calendar_projector(self, projector: Any | None) -> None:
        """注入飞书日历投影器（供晨间问候与准备度卡查询日历忙闲改期建议）。"""
        self._calendar_projector = projector

    def _get_plan_graph(self) -> Any:
        graph = getattr(self, "_plan_graph", None)
        if graph is None:
            graph = build_plan_generation_graph()
            self._plan_graph = graph
        return graph

    def _track_background_task(self, coro: Any, *, context: str) -> asyncio.Task[Any]:
        tasks: set[asyncio.Task[Any]] = getattr(self, "_background_tasks", set())
        self._background_tasks = tasks
        task = asyncio.create_task(coro)
        tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.error(
                    "飞书后台任务异常（%s）",
                    context,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_on_done)
        return task

    async def wait_for_background_tasks(self) -> None:
        """等待当前适配器已派发的后台规划任务全部完成（便于测试确定性断言）。"""
        tasks = list(getattr(self, "_background_tasks", set()))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _send_message_sync(
        self,
        target_id: str,
        *,
        msg_type: str,
        content: str,
    ) -> str | None:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        request = (
            CreateMessageRequest.builder()
            .receive_id_type("open_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(target_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        response = self._client.im.v1.message.create(request)
        if not response.success():
            logger.warning(
                "飞书发送消息失败: code=%s msg=%s",
                response.code,
                response.msg,
            )
            return None
        return response.data.message_id if response.data is not None else None

    def _patch_card_sync(self, message_id: str, content: str) -> bool:
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(PatchMessageRequestBody.builder().content(content).build())
            .build()
        )
        response = self._client.im.v1.message.patch(request)
        if not response.success():
            logger.warning(
                "飞书更新卡片失败: message_id=%s code=%s msg=%s",
                message_id,
                response.code,
                response.msg,
            )
            return False
        return True

    def _download_image_sync(self, message_id: str, image_key: str) -> bytes | None:
        from lark_oapi.api.im.v1 import GetMessageResourceRequest

        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(image_key)
            .type("image")
            .build()
        )
        response = self._client.im.v1.message_resource.get(request)
        if not response.success() or response.file is None:
            logger.warning(
                "飞书下载图片资源失败: message_id=%s code=%s msg=%s",
                message_id,
                response.code,
                response.msg,
            )
            return None
        return response.file.read()

    async def send_text(self, target_id: str, text: str) -> str | None:
        content = json.dumps({"text": text}, ensure_ascii=False)
        return await asyncio.to_thread(
            self._send_message_sync,
            target_id,
            msg_type="text",
            content=content,
        )

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        content = json.dumps(render_feishu_card(card), ensure_ascii=False)
        return await asyncio.to_thread(
            self._send_message_sync,
            target_id,
            msg_type="interactive",
            content=content,
        )

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        content = json.dumps(render_feishu_card(card), ensure_ascii=False)
        return await asyncio.to_thread(self._patch_card_sync, message_id, content)

    def _add_reaction_sync(self, message_id: str, emoji_type: str) -> bool:
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
        )

        request = (
            CreateMessageReactionRequest.builder()
            .message_id(message_id)
            .request_body(
                CreateMessageReactionRequestBody.builder()
                .reaction_type(Emoji.builder().emoji_type(emoji_type).build())
                .build()
            )
            .build()
        )
        response = self._client.im.v1.message_reaction.create(request)
        if not response.success():
            logger.warning(
                "飞书添加表情回复失败: message_id=%s emoji=%s code=%s msg=%s",
                message_id,
                emoji_type,
                response.code,
                response.msg,
            )
            return False
        return True

    async def add_message_reaction(
        self,
        message_id: str,
        emoji_type: str = FEISHU_IMAGE_ACK_EMOJI,
    ) -> bool:
        """给原消息添加表情回复表示收到（失败静默记录，不得影响主流程）。"""
        try:
            return await asyncio.to_thread(self._add_reaction_sync, message_id, emoji_type)
        except Exception:
            logger.warning(
                "飞书添加表情回复异常（已降级忽略）: message_id=%s emoji=%s",
                message_id,
                emoji_type,
                exc_info=True,
            )
            return False

    def _download_file_sync(self, message_id: str, file_key: str) -> bytes | None:
        from lark_oapi.api.im.v1 import GetMessageResourceRequest

        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type("file")
            .build()
        )
        response = self._client.im.v1.message_resource.get(request)
        if not response.success() or response.file is None:
            logger.warning(
                "飞书下载语音文件资源失败: message_id=%s code=%s msg=%s",
                message_id,
                response.code,
                response.msg,
            )
            return None
        return response.file.read()

    async def download_image_resource(self, message_id: str, image_key: str) -> bytes | None:
        return await asyncio.to_thread(self._download_image_sync, message_id, image_key)

    async def download_audio_resource(self, message_id: str, file_key: str) -> bytes | None:
        return await asyncio.to_thread(self._download_file_sync, message_id, file_key)

    async def _transcribe_audio(self, audio_bytes: bytes) -> str:
        return await transcribe_audio(audio_bytes)

    async def _cache_diet_preview(self, card_message_id: str, payload: dict[str, Any]) -> None:
        """将完整餐食预览明细按卡片 message_id 写入幂等表，供回调按钮服务端取回。"""
        async with AsyncSessionLocal() as session:
            await save_idempotent_response(
                session,
                idempotency_key=f"feishu_diet_preview:{card_message_id}",
                event_type="feishu_diet_preview",
                snapshot=payload,
            )
            await session.commit()

    async def _resolve_onboarding_prefill(
        self,
        open_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """从已有建档草稿或数据库画像提取表单预填值。"""
        async with AsyncSessionLocal() as session:
            draft = await get_idempotent_response(session, f"feishu_onboarding_draft:{open_id}")
            if isinstance(draft, dict):
                if isinstance(draft.get("profile_patch"), dict) and draft["profile_patch"]:
                    return dict(draft["profile_patch"])
                if isinstance(draft.get("form_values"), dict) and draft["form_values"]:
                    return dict(draft["form_values"])
            profile = await get_user_profile(session, user_id)
            if profile is not None:
                return profile.model_dump(exclude_none=True)
        return {}

    async def _launch_plan_generation(
        self,
        *,
        open_id: str,
        profile: UserProfile,
        progress_card_id: str,
        revision_count: int = 0,
        revision_feedback: str | None = None,
    ) -> str:
        """分配确定性 thread_id、写入 running 会话并在后台 Task 中驱动 PlanGenerationGraph。"""
        user_id = f"feishu_{open_id}"
        profile_dump = profile.model_dump(mode="json")

        async with AsyncSessionLocal() as session:
            draft = await get_idempotent_response(session, f"feishu_onboarding_draft:{open_id}")
            draft_data: dict[str, Any] = dict(draft) if isinstance(draft, dict) else {}
            next_seq = int(draft_data.get("thread_seq", 0)) + 1
            thread_id = f"thr_feishu_{open_id}_{next_seq}"

            await ensure_user(session, user_id, is_sandbox=self.is_sandbox)
            await upsert_user_profile(session, user_id, profile)
            await get_or_create_thread_run(
                session,
                thread_id=thread_id,
                owner_user_id=user_id,
                is_sandbox=self.is_sandbox,
            )
            await update_thread_run_status(session, thread_id, "running")

            draft_data.update(
                {
                    "stage": "generating",
                    "thread_seq": next_seq,
                    "latest_thread_id": thread_id,
                    "profile": profile_dump,
                    "profile_patch": profile.model_dump(exclude_none=True),
                    "revision_count": revision_count,
                    "last_revision_feedback": revision_feedback,
                    "pending_thread_id": None,
                }
            )
            await upsert_idempotent_response(
                session,
                idempotency_key=f"feishu_onboarding_draft:{open_id}",
                event_type="feishu_onboarding_draft",
                snapshot=draft_data,
            )
            memory_rows = await list_coach_memories_ranked(session, user_id, limit=15)
            memories_payload = [
                {
                    "category": m.category,
                    "content": m.content,
                    "confidence": m.confidence,
                }
                for m in memory_rows
            ]
            await session.commit()

        graph = self._get_plan_graph()
        graph_input: dict[str, Any] = {
            "user_id": user_id,
            "user_profile": profile,
            "revision_feedback": revision_feedback,
            "coach_memories": memories_payload,
        }
        graph_config = build_plan_graph_config(thread_id, is_sandbox=self.is_sandbox)
        sink = _FeishuPlanProgressSink(
            self,
            open_id=open_id,
            thread_id=thread_id,
            progress_card_id=progress_card_id,
            profile_dump=profile_dump,
            revision_count=revision_count,
            revision_feedback=revision_feedback,
        )
        self._track_background_task(
            run_plan_session(
                graph,
                thread_id=thread_id,
                graph_input=graph_input,
                graph_config=graph_config,
                sink=sink,
            ),
            context=f"plan_gen:{thread_id}",
        )
        return thread_id

    async def handle_feishu_message_async(
        self,
        open_id: str,
        message_id: str,
        text: str,
        image_key: str | None = None,
        audio_file_key: str | None = None,
        audio_duration_ms: int | None = None,
    ) -> CoachReply | None:
        """遵循 ADR-13 3 秒瞬时 ACK 铁律：去重 → 表情/占位卡 → 语音转写 → 建档/调整/教练路由。"""
        if not is_allowed_feishu_sender(open_id, self.owner_open_id):
            logger.info("忽略非主人白名单飞书消息: open_id=%s", open_id)
            return None

        async with AsyncSessionLocal() as session:
            claimed = await claim_idempotency_key(
                session,
                idempotency_key=f"feishu_msg:{message_id}",
                event_type="feishu_msg",
                snapshot={"open_id": open_id, "message_id": message_id},
            )
            await session.commit()
        if not claimed:
            logger.info("跳过重复飞书消息: message_id=%s", message_id)
            return None

        user_id = f"feishu_{open_id}"
        voice_echo_prefix: str | None = None

        # 语音消息：表情 ACK → 时长/大小校验 → ASR 转写 → 回显并复用完整文本路由
        if audio_file_key:
            try:
                await self.add_message_reaction(message_id, FEISHU_IMAGE_ACK_EMOJI)
            except Exception:
                logger.warning(
                    "语音表情回复异常（已忽略）: message_id=%s",
                    message_id,
                    exc_info=True,
                )

            duration_err = validate_audio_limits(duration_ms=audio_duration_ms)
            if duration_err:
                reject_card = CoachCard(
                    title="语音暂不支持处理",
                    theme="orange",
                    markdown_body=duration_err,
                )
                await self.send_card(open_id, reject_card)
                return CoachReply(intent="help", text=duration_err)

            audio_bytes = await self.download_audio_resource(message_id, audio_file_key)
            size_err = validate_audio_limits(audio_bytes=audio_bytes or b"")
            if size_err or audio_bytes is None:
                err_msg = size_err or "语音下载失败，请稍后重试或直接发文字告诉我。"
                reject_card = CoachCard(
                    title="语音暂不支持处理",
                    theme="orange",
                    markdown_body=err_msg,
                )
                await self.send_card(open_id, reject_card)
                return CoachReply(intent="help", text=err_msg)

            if not is_asr_configured():
                guide_card = build_voice_guidance_card()
                await self.send_card(open_id, guide_card)
                return CoachReply(intent="help", text=guide_card.markdown_body)

            try:
                transcript = (await self._transcribe_audio(audio_bytes)).strip()
            except AppException as exc:
                if exc.error == ErrorCode.SSRF_BLOCKED:
                    err_detail = exc.detail or exc.error.message
                    logger.warning("ASR 端点被 SSRF 白名单拦截: %s", err_detail)
                    blocked_card = CoachCard(
                        title="语音识别配置未通过安全校验",
                        theme="orange",
                        markdown_body=(
                            f"{err_detail}。\n\n"
                            "请在飞书里长按语音按钮选择「转文字发送」，"
                            "或联系部署者修正 ASR_BASE_URL。"
                        ),
                    )
                    await self.send_card(open_id, blocked_card)
                    return CoachReply(intent="help", text=blocked_card.markdown_body)
                logger.warning("语音转写失败（降级指引）: message_id=%s err=%s", message_id, exc)
                guide_card = build_voice_guidance_card("刚刚语音识别未能成功。")
                await self.send_card(open_id, guide_card)
                return CoachReply(intent="help", text=guide_card.markdown_body)
            except AsrNotConfiguredError:
                guide_card = build_voice_guidance_card()
                await self.send_card(open_id, guide_card)
                return CoachReply(intent="help", text=guide_card.markdown_body)
            except Exception:
                logger.warning("语音转写异常（降级指引）: message_id=%s", message_id, exc_info=True)
                guide_card = build_voice_guidance_card("刚刚语音识别遇到临时异常。")
                await self.send_card(open_id, guide_card)
                return CoachReply(intent="help", text=guide_card.markdown_body)

            if not transcript:
                guide_card = build_voice_guidance_card("没有听清这段语音的内容。")
                await self.send_card(open_id, guide_card)
                return CoachReply(intent="help", text=guide_card.markdown_body)

            voice_echo_prefix = f"我听到的是：{transcript}"
            text = transcript
            placeholder_id = await self.send_card(
                open_id,
                CoachCard(
                    title="正在处理语音消息",
                    theme="blue",
                    markdown_body=f"{voice_echo_prefix}\n\n正在为你分析处理...",
                ),
            )
        # 图片消息：用表情回复取代占位卡片（失败不影响主流程），完成后发送新卡片
        elif image_key:
            try:
                await self.add_message_reaction(message_id, FEISHU_IMAGE_ACK_EMOJI)
            except Exception:
                logger.warning(
                    "图片表情回复异常（已忽略）: message_id=%s",
                    message_id,
                    exc_info=True,
                )
            placeholder_id = None
        else:
            placeholder_id = await self.send_card(open_id, build_processing_card())

        try:
            # 1. 文字消息前置路由：待调整意见 / 显式建档触发
            if not image_key:
                async with AsyncSessionLocal() as session:
                    draft = await get_idempotent_response(
                        session, f"feishu_onboarding_draft:{open_id}"
                    )
                    active_plan = await get_active_plan(session, user_id)

                if isinstance(draft, dict) and draft.get("stage") == "awaiting_revision":
                    return await self._handle_revision_message(
                        open_id=open_id,
                        text=text,
                        draft=draft,
                        placeholder_id=placeholder_id,
                    )

                if text.strip() == "重新同步日历":
                    async with AsyncSessionLocal() as session:
                        await clear_capability_unavailable(session, user_id, "calendar")
                        await clear_capability_unavailable(session, user_id, "freebusy")
                        await enqueue_projection(
                            session,
                            job_type="calendar_sync_plan",
                            entity_ref={
                                "user_id": user_id,
                                "entity_type": "active_plan",
                                "entity_id": "manual_resync",
                            },
                            dedupe_key=f"calendar_sync_plan:{user_id}",
                        )
                        await session.commit()
                    reply = CoachReply(
                        intent="help",
                        text="已重置飞书日历状态并重新触发同步，未来 14 天训练日程将在后台写入。",
                    )
                    resync_card = CoachCard(
                        title="已触发重新同步日历",
                        theme="green",
                        markdown_body=reply.text,
                    )
                    if placeholder_id:
                        await self.update_card(placeholder_id, resync_card)
                    else:
                        await self.send_card(open_id, resync_card)
                    return reply

                if text.strip() == "重新开启文档":
                    async with AsyncSessionLocal() as session:
                        await clear_capability_unavailable(session, user_id, "docs")
                        await enqueue_projection(
                            session,
                            job_type="docs_sync_exercise_manual",
                            entity_ref={
                                "user_id": user_id,
                                "entity_type": "active_plan",
                                "entity_id": "manual_reenable_docs",
                            },
                            dedupe_key=f"docs_sync_exercise_manual:{user_id}",
                        )
                        await session.commit()
                    reply = CoachReply(
                        intent="help",
                        text="已重新开启飞书云文档同步，个人动作手册与后续月报将自动写入云文档。",
                    )
                    reenable_card = CoachCard(
                        title="已重新开启飞书云文档",
                        theme="green",
                        markdown_body=reply.text,
                    )
                    if placeholder_id:
                        await self.update_card(placeholder_id, reenable_card)
                    else:
                        await self.send_card(open_id, reenable_card)
                    return reply

                if is_explicit_rebuild_text(text):
                    triage = evaluate_safety_triage(raw_text=text)
                    if triage.blocked:
                        reply = CoachReply(intent="safety_blocked", text=triage.message or "")
                        final_card = build_coach_reply_card(reply)
                    else:
                        prefill = await self._resolve_onboarding_prefill(open_id, user_id)
                        async with AsyncSessionLocal() as session:
                            draft_data = dict(draft) if isinstance(draft, dict) else {}
                            draft_data["stage"] = "filling_profile"
                            draft_data["revision_count"] = 0
                            draft_data["pending_thread_id"] = None
                            await upsert_idempotent_response(
                                session,
                                idempotency_key=f"feishu_onboarding_draft:{open_id}",
                                event_type="feishu_onboarding_draft",
                                snapshot=draft_data,
                            )
                            await session.commit()
                        reply = CoachReply(intent="help", text="请填写建档表单开启专属计划。")
                        final_card = build_onboarding_form_card(values=prefill)

                    if placeholder_id:
                        await self.update_card(placeholder_id, final_card)
                    else:
                        await self.send_card(open_id, final_card)
                    return reply
            else:
                active_plan = None

            # 2. 常规单窗编排（图片识图 / 安全分诊 / #telemetry / 预算 / 记忆 / 疲劳 / 帮助）
            image_bytes: bytes | None = None
            if image_key:
                image_bytes = await self.download_image_resource(message_id, image_key)

            workbook_url: str | None = None

            async def _on_stream_partial(partial_text: str) -> None:
                if not placeholder_id:
                    return
                body = (
                    f"> {voice_echo_prefix}\n\n{partial_text}"
                    if voice_echo_prefix
                    else partial_text
                )
                await self._safe_update_card(
                    placeholder_id,
                    CoachCard(
                        title="Pulse-Coach 私人教练",
                        theme="blue",
                        markdown_body=body,
                    ),
                )

            chat_llm_override = getattr(self, "_chat_llm", None)
            throttle_secs = float(getattr(self, "_stream_throttle_seconds", 0.8))
            async with AsyncSessionLocal() as session:
                reply = await handle_coach_message(
                    session,
                    user_id=user_id,
                    text=text,
                    image_bytes=image_bytes,
                    is_sandbox=self.is_sandbox,
                    on_stream_update=_on_stream_partial if placeholder_id else None,
                    stream_throttle_seconds=throttle_secs,
                    chat_llm=chat_llm_override,
                )
                if reply.card_type == "readiness":
                    wb = await get_feishu_workbook(session, user_id)
                    if wb is not None and wb.url:
                        workbook_url = wb.url

            # 无生效计划且未命中已有快路（落入 help）-> 引导建档表单卡片
            if not image_key and active_plan is None and reply.intent == "help":
                prefill = await self._resolve_onboarding_prefill(open_id, user_id)
                final_card = build_onboarding_form_card(values=prefill)
            else:
                final_card = build_coach_reply_card(reply, workbook_url=workbook_url)
        except Exception as exc:
            logger.exception("处理飞书消息失败: open_id=%s message_id=%s", open_id, message_id)
            reply = CoachReply(
                intent="help",
                text=f"处理消息时遇到临时异常，请稍后重试（{type(exc).__name__}）。",
            )
            final_card = CoachCard(
                title="处理暂未完成",
                theme="orange",
                markdown_body=reply.text,
            )

        if voice_echo_prefix and final_card.body_elements is None:
            final_card = CoachCard(
                title=final_card.title,
                theme=final_card.theme,
                markdown_body=f"> {voice_echo_prefix}\n\n{final_card.markdown_body}",
                actions=final_card.actions,
            )

        if placeholder_id:
            if reply.card_type == "diet_preview" and reply.card_payload:
                await self._cache_diet_preview(placeholder_id, reply.card_payload)
            await self.update_card(placeholder_id, final_card)
        else:
            sent_id = await self.send_card(open_id, final_card)
            if sent_id and reply.card_type == "diet_preview" and reply.card_payload:
                await self._cache_diet_preview(sent_id, reply.card_payload)
        return reply

    async def _handle_revision_message(
        self,
        *,
        open_id: str,
        text: str,
        draft: dict[str, Any],
        placeholder_id: str | None,
    ) -> CoachReply:
        """处理处于「等待调整意见」状态的文字回复：安全闸门 → resume(False) → 新一轮生成。"""
        user_id = f"feishu_{open_id}"
        triage = evaluate_safety_triage(raw_text=text)
        if triage.blocked:
            async with AsyncSessionLocal() as session:
                updated = dict(draft)
                updated["stage"] = "safety_blocked"
                updated["pending_thread_id"] = None
                await upsert_idempotent_response(
                    session,
                    idempotency_key=f"feishu_onboarding_draft:{open_id}",
                    event_type="feishu_onboarding_draft",
                    snapshot=updated,
                )
                await session.commit()
            reply = CoachReply(intent="safety_blocked", text=triage.message or "")
            card = build_coach_reply_card(reply)
            if placeholder_id:
                await self.update_card(placeholder_id, card)
            else:
                await self.send_card(open_id, card)
            return reply

        pending_thread_id = str(draft.get("pending_thread_id") or "").strip()
        profile_raw = draft.get("profile")
        if not isinstance(profile_raw, dict):
            card = build_onboarding_form_card()
            if placeholder_id:
                await self.update_card(placeholder_id, card)
            else:
                await self.send_card(open_id, card)
            return CoachReply(intent="help", text="建档草稿已过期，请重新填写档案。")

        if pending_thread_id:
            async with AsyncSessionLocal() as session:
                run_row = await get_thread_run(session, pending_thread_id)
                if run_row is not None:
                    await approve_plan_session(
                        session,
                        self._get_plan_graph(),
                        thread_id=pending_thread_id,
                        user_id=user_id,
                        is_sandbox=self.is_sandbox,
                        expected_version=run_row.plan_version,
                        approved=False,
                        feedback=text,
                    )

        profile = UserProfile.model_validate(profile_raw)
        next_revision_count = int(draft.get("revision_count", 0)) + 1
        progress_card = build_plan_progress_card(
            "安全检查",
            note=f"已收到第 {next_revision_count} 轮调整意见，正在重新制定方案...",
        )
        if placeholder_id:
            await self.update_card(placeholder_id, progress_card)
            progress_card_id = placeholder_id
        else:
            progress_card_id = await self.send_card(open_id, progress_card) or ""

        if progress_card_id:
            await self._launch_plan_generation(
                open_id=open_id,
                profile=profile,
                progress_card_id=progress_card_id,
                revision_count=next_revision_count,
                revision_feedback=text.strip(),
            )
        return CoachReply(intent="help", text="已收到调整意见，正在重新生成方案。")

    async def _safe_update_card(self, message_id: str, card: CoachCard) -> bool:
        """安全更新卡片，避免失败兜底 Patch 自身异常再次向外抛出。"""
        try:
            return await self.update_card(message_id, card)
        except Exception:
            logger.exception("更新飞书失败提示卡片异常: message_id=%s", message_id)
            return False

    async def handle_card_action_async(
        self,
        open_id: str,
        open_message_id: str,
        action_id: str,
        value: dict[str, Any] | None = None,
        form_value: dict[str, Any] | None = None,
    ) -> CoachCard | None:
        """处理飞书 Card JSON 2.0 按钮/表单回调（白名单 + 幂等防重 + 异常兜底与可重试收口）。"""
        if not is_allowed_feishu_sender(open_id, self.owner_open_id):
            logger.info(
                "忽略非主人白名单飞书卡片回调: open_id=%s action_id=%s",
                open_id,
                action_id,
            )
            return None

        try:
            return await self._dispatch_card_action(
                open_id=open_id,
                open_message_id=open_message_id,
                action_id=action_id,
                value=value,
                form_value=form_value,
            )
        except Exception:
            logger.exception(
                "处理飞书卡片回调失败: action_id=%s message_id=%s",
                action_id,
                open_message_id,
            )
            retry_actions = (
                _diet_preview_quick_actions() if action_id == "diet_confirm_meal" else []
            )
            failure_card = CoachCard(
                title="处理失败",
                theme="orange",
                markdown_body="处理失败，请稍后重试",
                actions=retry_actions,
            )
            await self._safe_update_card(open_message_id, failure_card)
            return failure_card

    async def _dispatch_card_action(
        self,
        *,
        open_id: str,
        open_message_id: str,
        action_id: str,
        value: dict[str, Any] | None = None,
        form_value: dict[str, Any] | None = None,
    ) -> CoachCard | None:
        user_id = f"feishu_{open_id}"
        action_key = f"feishu_card_action:{open_message_id}"
        draft_key = f"feishu_onboarding_draft:{open_id}"

        # --- M1 建档表单提交 ---
        if action_id == "onboarding_submit_profile":
            patch, errors = parse_onboarding_form(form_value)
            raw_echo = dict(form_value) if isinstance(form_value, dict) else {}
            if errors:
                async with AsyncSessionLocal() as session:
                    existing = await get_idempotent_response(session, draft_key)
                    draft_data = dict(existing) if isinstance(existing, dict) else {}
                    merged_echo = dict(draft_data.get("form_values") or {})
                    merged_echo.update(raw_echo)
                    draft_data["stage"] = "filling_profile"
                    draft_data["form_values"] = merged_echo
                    await upsert_idempotent_response(
                        session,
                        idempotency_key=draft_key,
                        event_type="feishu_onboarding_draft",
                        snapshot=draft_data,
                    )
                    await session.commit()
                retry_form_card = build_onboarding_form_card(values=merged_echo, errors=errors)
                await self.update_card(open_message_id, retry_form_card)
                return retry_form_card

            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id},
                )
                if not claimed:
                    await session.commit()
                    return None
                existing = await get_idempotent_response(session, draft_key)
                draft_data = dict(existing) if isinstance(existing, dict) else {}
                patch_dict = patch.model_dump(exclude_none=True)
                draft_data.update(
                    {
                        "stage": "awaiting_parq",
                        "profile_patch": patch_dict,
                        "form_values": patch_dict,
                        "revision_count": 0,
                        "pending_thread_id": None,
                    }
                )
                await upsert_idempotent_response(
                    session,
                    idempotency_key=draft_key,
                    event_type="feishu_onboarding_draft",
                    snapshot=draft_data,
                )
                await session.commit()

            submitted_card = CoachCard(
                title="基础档案已提交",
                theme="green",
                markdown_body="基础档案已保存，请完成下方的 **PAR-Q+ 运动安全筛查** 卡片。",
            )
            await self.update_card(open_message_id, submitted_card)
            parq_card = build_parq_card()
            await self.send_card(open_id, parq_card)
            return parq_card

        # --- M1 PAR-Q 安全筛查提交 ---
        if action_id == "onboarding_submit_parq":
            red_flags, errors = parse_parq_form(form_value)
            if errors:
                parq_err_card = build_parq_card(errors=errors)
                await self.update_card(open_message_id, parq_err_card)
                return parq_err_card

            async with AsyncSessionLocal() as session:
                existing_action = await get_idempotent_response(session, action_key)
                if existing_action is not None:
                    return None
                draft = await get_idempotent_response(session, draft_key)
                if not isinstance(draft, dict) or not isinstance(draft.get("profile_patch"), dict):
                    expired = CoachCard(
                        title="建档会话已过期",
                        theme="orange",
                        markdown_body="建档草稿不存在或已过期，请发送「开始」重新填写基础档案。",
                    )
                    await self.update_card(open_message_id, expired)
                    return expired

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id, "red_flags": list(red_flags)},
                )
                if not claimed:
                    await session.commit()
                    return None

                profile_data = dict(draft["profile_patch"])
                profile_data["medical_red_flags"] = list(red_flags)
                profile_data["parq_confirmed"] = True
                profile = UserProfile.model_validate(profile_data)

                await ensure_user(session, user_id, is_sandbox=self.is_sandbox)
                await upsert_user_profile(session, user_id, profile)

                if red_flags:
                    triage = evaluate_safety_triage(profile=profile)
                    safety_msg = triage.message or "检测到运动医疗高危风险，请先咨询执业医师。"
                    draft_data = dict(draft)
                    draft_data["stage"] = "safety_blocked"
                    draft_data["profile"] = profile.model_dump(mode="json")
                    draft_data["safety_message"] = safety_msg
                    await upsert_idempotent_response(
                        session,
                        idempotency_key=draft_key,
                        event_type="feishu_onboarding_draft",
                        snapshot=draft_data,
                    )
                    await session.commit()
                    red_card = CoachCard(
                        title="医疗安全风险提示",
                        theme="red",
                        markdown_body=safety_msg,
                    )
                    await self.update_card(open_message_id, red_card)
                    return red_card

                await session.commit()

            parq_ok_card = CoachCard(
                title="PAR-Q+ 安全筛查已通过",
                theme="green",
                markdown_body="安全筛查已确认无高危红线，正在后台为你制定专属训练与饮食方案...",
            )
            await self.update_card(open_message_id, parq_ok_card)
            progress_card = build_plan_progress_card("安全检查")
            progress_msg_id = await self.send_card(open_id, progress_card)
            if progress_msg_id:
                await self._launch_plan_generation(
                    open_id=open_id,
                    profile=profile,
                    progress_card_id=progress_msg_id,
                    revision_count=0,
                    revision_feedback=None,
                )
            return progress_card

        # --- M1 HITL 方案确认生效 ---
        if action_id == "plan_approve":
            async with AsyncSessionLocal() as session:
                existing_action = await get_idempotent_response(session, action_key)
                if existing_action is not None:
                    return None

                preview_meta = await get_idempotent_response(
                    session,
                    f"feishu_plan_preview:{open_message_id}",
                )
                if not isinstance(preview_meta, dict) or not preview_meta.get("thread_id"):
                    expired = CoachCard(
                        title="方案预览已过期",
                        theme="orange",
                        markdown_body="方案预览已过期，请发送「开始」重新生成。",
                    )
                    await self.update_card(open_message_id, expired)
                    return expired

                thread_id = str(preview_meta["thread_id"])
                run_row = await get_thread_run(session, thread_id)
                if run_row is None:
                    expired = CoachCard(
                        title="方案会话不存在",
                        theme="orange",
                        markdown_body="未找到对应编排会话，请发送「开始」重新生成。",
                    )
                    await self.update_card(open_message_id, expired)
                    return expired

                res = await approve_plan_session(
                    session,
                    self._get_plan_graph(),
                    thread_id=thread_id,
                    user_id=user_id,
                    is_sandbox=self.is_sandbox,
                    expected_version=run_row.plan_version,
                    approved=True,
                )
                await save_idempotent_response(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={
                        "action_id": action_id,
                        "thread_id": thread_id,
                        "plan_id": res.plan_id,
                        "plan_version": res.plan_version,
                    },
                )
                draft = await get_idempotent_response(session, draft_key)
                draft_data = dict(draft) if isinstance(draft, dict) else {}
                draft_data["stage"] = "completed"
                draft_data["pending_thread_id"] = None
                await upsert_idempotent_response(
                    session,
                    idempotency_key=draft_key,
                    event_type="feishu_onboarding_draft",
                    snapshot=draft_data,
                )
                await session.commit()

            approved_card = build_plan_approved_card(res.plan_version)
            await self.update_card(open_message_id, approved_card)
            return approved_card

        # --- M1 HITL 我要调整 ---
        if action_id == "plan_revise":
            async with AsyncSessionLocal() as session:
                existing_action = await get_idempotent_response(session, action_key)
                if existing_action is not None:
                    return None

                preview_meta = await get_idempotent_response(
                    session,
                    f"feishu_plan_preview:{open_message_id}",
                )
                if not isinstance(preview_meta, dict) or not preview_meta.get("thread_id"):
                    expired = CoachCard(
                        title="方案预览已过期",
                        theme="orange",
                        markdown_body="方案预览已过期，请发送「开始」重新生成。",
                    )
                    await self.update_card(open_message_id, expired)
                    return expired

                draft = await get_idempotent_response(session, draft_key)
                draft_data = dict(draft) if isinstance(draft, dict) else {}
                revision_count = int(
                    draft_data.get("revision_count", preview_meta.get("revision_count", 0))
                )
                if revision_count >= MAX_REVISION_ROUNDS:
                    workout_raw = preview_meta.get("workout_plan")
                    diet_raw = preview_meta.get("diet_plan")
                    limit_card = build_plan_preview_card(
                        workout_plan=(
                            WorkoutPlan.model_validate(workout_raw) if workout_raw else None
                        ),
                        diet_plan=DietPlan.model_validate(diet_raw) if diet_raw else None,
                        policy_warnings=list(preview_meta.get("policy_warnings") or []),
                        is_fallback=bool(preview_meta.get("is_fallback", False)),
                        revision_round=revision_count,
                        allow_revise=False,
                        extra_notice=(
                            f"⚠️ 每份画像最多调整 **{MAX_REVISION_ROUNDS} 轮**，"
                            "请先点击「确认生效」采纳当前方案；之后随时可以发送「重新生成」。"
                        ),
                    )
                    await self.update_card(open_message_id, limit_card)
                    return limit_card

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id, "thread_id": preview_meta["thread_id"]},
                )
                if not claimed:
                    await session.commit()
                    return None

                draft_data.update(
                    {
                        "stage": "awaiting_revision",
                        "pending_thread_id": str(preview_meta["thread_id"]),
                        "pending_preview_message_id": open_message_id,
                        "revision_count": revision_count,
                        "profile": preview_meta.get("profile") or draft_data.get("profile"),
                    }
                )
                await upsert_idempotent_response(
                    session,
                    idempotency_key=draft_key,
                    event_type="feishu_onboarding_draft",
                    snapshot=draft_data,
                )
                await session.commit()

            revise_prompt_card = CoachCard(
                title="等待你的调整意见",
                theme="blue",
                markdown_body=(
                    "请直接回复你想调整的地方（例如：希望减少下肢跳跃动作、想把训练安排在周末、"
                    "或者换掉某种你不喜欢的食材）。"
                ),
            )
            await self.update_card(open_message_id, revise_prompt_card)
            return revise_prompt_card

        # --- M1 方案生成失败后点击重试 ---
        if action_id == "plan_retry":
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id},
                )
                if not claimed:
                    await session.commit()
                    return None
                retry_meta = await get_idempotent_response(
                    session,
                    f"feishu_plan_preview:{open_message_id}",
                )
                draft = await get_idempotent_response(session, draft_key)
                await session.commit()

            profile_raw = (retry_meta.get("profile") if isinstance(retry_meta, dict) else None) or (
                draft.get("profile") if isinstance(draft, dict) else None
            )
            if not isinstance(profile_raw, dict):
                expired = CoachCard(
                    title="重试信息已过期",
                    theme="orange",
                    markdown_body="未找到待重试的建档画像，请发送「开始」重新填写。",
                )
                await self.update_card(open_message_id, expired)
                return expired

            profile = UserProfile.model_validate(profile_raw)
            revision_count = int(
                (retry_meta or {}).get("revision_count", (draft or {}).get("revision_count", 0))
            )
            revision_feedback = (retry_meta or {}).get("revision_feedback") or (draft or {}).get(
                "last_revision_feedback"
            )
            retrying_card = CoachCard(
                title="已发起重试",
                theme="blue",
                markdown_body="已为你重新发起方案生成，请留意下方新的进度卡片。",
            )
            await self.update_card(open_message_id, retrying_card)
            progress_card = build_plan_progress_card("安全检查")
            new_progress_id = await self.send_card(open_id, progress_card)
            if new_progress_id:
                await self._launch_plan_generation(
                    open_id=open_id,
                    profile=profile,
                    progress_card_id=new_progress_id,
                    revision_count=revision_count,
                    revision_feedback=revision_feedback,
                )
            return progress_card

        if action_id == "diet_confirm_meal":
            async with AsyncSessionLocal() as session:
                existing_action = await get_idempotent_response(session, action_key)
                if existing_action is not None:
                    return None

                preview_snapshot = await get_idempotent_response(
                    session,
                    f"feishu_diet_preview:{open_message_id}",
                )
                if preview_snapshot is None:
                    expired_card = CoachCard(
                        title="预览已过期",
                        theme="orange",
                        markdown_body="预览已过期，请重新拍照",
                    )
                    await self.update_card(open_message_id, expired_card)
                    return expired_card

                preview = MealEstimatePreview.model_validate(preview_snapshot)
                confirm_req = MealConfirmRequest(
                    client_request_id=open_message_id,
                    meal_type=preview.meal_type,
                    logging_precision=preview.logging_precision,
                    items=preview.items,
                )
                result = await confirm_meal_service(
                    session,
                    user_id=user_id,
                    is_sandbox=self.is_sandbox,
                    request=confirm_req,
                )
                await save_idempotent_response(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id, "log_id": result.log_id},
                )
                await session.commit()

            if result.idempotent_replay:
                return None

            lines = [
                (
                    f"已入账 **{result.calories:.0f} kcal**"
                    f"（蛋白 {result.protein_g:.1f}g / 碳水 {result.carbs_g:.1f}g / "
                    f"脂肪 {result.fat_g:.1f}g）"
                )
            ]
            if (
                result.budget.budget_status == "no_plan"
                or result.budget.remaining_calories is None
                or result.budget.remaining_protein_g is None
            ):
                lines.append(
                    f"今日已摄入 {result.budget.consumed_calories:.0f} kcal"
                    "（当前尚未激活饮食计划，暂无法计算剩余预算）"
                )
            else:
                lines.append(
                    f"今日剩余预算：**{result.budget.remaining_calories:.0f} kcal**"
                    f"（剩余蛋白 {result.budget.remaining_protein_g:.1f}g）"
                )
            if result.rebalance.action != "none" and result.rebalance.message:
                lines.append(result.rebalance.message)

            confirmed_card = CoachCard(
                title="餐食已入账",
                theme="green",
                markdown_body="\n\n".join(lines),
            )
            await self.update_card(open_message_id, confirmed_card)
            return confirmed_card

        if action_id == "diet_discard_meal":
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id},
                )
                await session.commit()
            if not claimed:
                return None

            discard_card = CoachCard(
                title="已放弃本次记录",
                theme="blue",
                markdown_body="已放弃本次记录",
            )
            await self.update_card(open_message_id, discard_card)
            return discard_card

        if action_id in _READINESS_ACTION_LABELS:
            choice_label = _READINESS_ACTION_LABELS[action_id]
            mode = _READINESS_ACTION_TO_MODE[action_id]
            raw_date_str = str((value or {}).get("local_date") or "").strip()

            async with AsyncSessionLocal() as session:
                existing_action = await get_idempotent_response(session, action_key)
                if existing_action is not None:
                    return None

                profile = await get_user_profile(session, user_id)
                tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                target_date: date | None = None
                if raw_date_str:
                    try:
                        target_date = date.fromisoformat(raw_date_str)
                    except ValueError:
                        target_date = None
                local_date = resolve_local_date(tz_name, target_date)

                # 服务端安全熔断防线最高优先：当日触发医疗高危熔断时，全部按钮一律拒绝且不附训练按钮
                safety_block = await get_safety_blocked_day(session, user_id, local_date)
                if safety_block is not None:
                    safety_msg = str(
                        safety_block.get("message") or "检测到运动医疗高危风险，请先停止训练。"
                    )
                    blocked_safety_card = CoachCard(
                        title="医疗安全风险提示",
                        theme="red",
                        markdown_body=(
                            f"{safety_msg}\n\n请先咨询医生。今天不再安排训练，"
                            "身体恢复后明天早上的状态签到会重新评估。"
                        ),
                    )
                    await self.update_card(open_message_id, blocked_safety_card)
                    return blocked_safety_card

                if await has_completed_workout_on_date(session, user_id, local_date):
                    claimed = await claim_idempotency_key(
                        session,
                        idempotency_key=action_key,
                        event_type="feishu_card_action",
                        snapshot={
                            "action_id": action_id,
                            "choice": choice_label,
                            "rejected_reason": "already_completed",
                            "local_date": local_date.isoformat(),
                        },
                    )
                    await session.commit()
                    if not claimed:
                        return None
                    done_card = CoachCard(
                        title="今日训练已完成",
                        theme="green",
                        markdown_body="今天已完成训练，不再调整",
                    )
                    await self.update_card(open_message_id, done_card)
                    return done_card

                # 服务端普通红灯防线（分数 < 50 且未熔断）：仅拒绝「照常练」，允许主动恢复或降载
                if action_id == "readiness_keep_plan":
                    latest_score = await get_latest_readiness_score_on_date(
                        session, user_id, local_date
                    )
                    if latest_score is not None and latest_score < 50:
                        blocked_card = CoachCard(
                            title="红灯日不支持照常练",
                            theme="red",
                            markdown_body=(
                                "今天恢复度为红灯，为安全起见不支持照常练，"
                                "可以选择改主动恢复或接受降载"
                            ),
                            actions=_readiness_quick_actions(
                                local_date.isoformat(),
                                zone="red",
                            ),
                        )
                        await self.update_card(open_message_id, blocked_card)
                        return blocked_card

                active_plan = await get_active_plan(session, user_id)
                adjusted_day: DailyWorkout | None = None
                if active_plan is not None and active_plan.workout_plan:
                    workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
                    existing_override = await get_daily_session_override(
                        session, user_id, local_date
                    )
                    # original_day 始终取自周模板（防二次降载叠乘）
                    original_day = next(
                        (
                            day
                            for day in workout_plan.weekly_schedule
                            if day.day_index == local_date.isoweekday()
                        ),
                        None,
                    )
                    if (
                        original_day is None
                        and existing_override is not None
                        and existing_override.plan_id == active_plan.id
                    ):
                        original_day = DailyWorkout.model_validate(existing_override.original_day)

                    if original_day is not None:
                        adjusted_day = compute_daily_override(original_day, mode=mode)
                        await upsert_daily_session_override(
                            session,
                            user_id=user_id,
                            local_date=local_date,
                            plan_id=active_plan.id,
                            plan_version=active_plan.plan_version,
                            mode=mode,
                            original_day=original_day,
                            adjusted_day=adjusted_day,
                            source="readiness_button",
                        )

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={
                        "action_id": action_id,
                        "choice": choice_label,
                        "mode": mode,
                        "local_date": local_date.isoformat(),
                        "value": value or {},
                    },
                )
                if not claimed:
                    await session.rollback()
                    return None

                wb = await get_feishu_workbook(session, user_id)
                workbook_url = wb.url if (wb is not None and wb.url) else None
                await session.commit()

            body_lines = [f"已选择：{choice_label}"]
            if adjusted_day is not None:
                body_lines.append(format_daily_workout_summary(adjusted_day))
            card_actions: list[QuickAction] = []
            if workbook_url:
                card_actions.append(
                    QuickAction(
                        label="打开训练本",
                        action_id="open_workbook",
                        style="primary",
                        url=workbook_url,
                    )
                )
            choice_card = CoachCard(
                title="今日准备度选择已记录",
                theme="green",
                markdown_body="\n\n".join(body_lines),
                actions=card_actions,
            )
            await self.update_card(open_message_id, choice_card)
            return choice_card

        # --- M3a 晨间主动问候表单提交 ---
        if action_id == "morning_checkin_submit":
            checkin_action_key = f"feishu_morning_checkin:{open_message_id}"
            raw_date_str = str((value or {}).get("local_date") or "").strip()
            target_date_opt: date | None = None
            if raw_date_str:
                try:
                    target_date_opt = date.fromisoformat(raw_date_str)
                except ValueError:
                    target_date_opt = None

            bio, errors = parse_morning_checkin_form(form_value, local_date=target_date_opt)
            if errors or bio is None:
                err_card = build_morning_checkin_card(
                    local_date_str=raw_date_str or None,
                    values=dict(form_value) if isinstance(form_value, dict) else {},
                    errors=errors,
                )
                await self.update_card(open_message_id, err_card)
                return err_card

            async with AsyncSessionLocal() as session:
                existing_checkin = await get_idempotent_response(session, checkin_action_key)
                if existing_checkin is not None:
                    return None

                daily_res = await run_daily_adapt_service(
                    session,
                    user_id=user_id,
                    is_sandbox=self.is_sandbox,
                    bio=bio,
                    override_source="morning_checkin",
                    commit=False,
                )
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=checkin_action_key,
                    event_type="feishu_morning_checkin",
                    snapshot={
                        "action_id": action_id,
                        "local_date": daily_res.local_date.isoformat(),
                        "safety_blocked": daily_res.safety_blocked,
                    },
                )
                if not claimed:
                    await session.rollback()
                    return None

                wb = await get_feishu_workbook(session, user_id)
                workbook_url = wb.url if (wb is not None and wb.url) else None
                effective_day = daily_res.adjusted_day
                if effective_day is None and not daily_res.safety_blocked:
                    effective_day = await get_effective_day(
                        session,
                        user_id,
                        daily_res.local_date,
                    )
                await session.commit()

            if daily_res.safety_blocked:
                safety_card = CoachCard(
                    title="医疗安全风险提示",
                    theme="red",
                    markdown_body=daily_res.safety_message or daily_res.adjustment_summary,
                )
                await self.update_card(open_message_id, safety_card)
                return safety_card

            enriched_res = daily_res.model_copy(update={"adjusted_day": effective_day})
            reply = CoachReply(
                intent="telemetry",
                text=enriched_res.adjustment_summary,
                card_type="readiness",
                card_payload=enriched_res.model_dump(mode="json"),
            )
            result_card = build_coach_reply_card(reply, workbook_url=workbook_url)

            # M3c: 若今日为训练日且未完赛，查询日历忙闲，有冲突时追加 ≤2 个改期候选按钮
            cal_projector = getattr(self, "_calendar_projector", None)
            if cal_projector is not None and not daily_res.already_completed_today:
                async with AsyncSessionLocal() as fb_session:
                    suggestion = await cal_projector.suggest_reschedule_for_day(
                        fb_session,
                        user_id,
                        daily_res.local_date,
                    )
                    if suggestion is not None and suggestion.candidates:
                        await upsert_idempotent_response(
                            fb_session,
                            idempotency_key=f"feishu_reschedule_candidates:{open_message_id}",
                            event_type="feishu_reschedule_candidates",
                            snapshot={
                                "local_date": daily_res.local_date.isoformat(),
                                "original_time": suggestion.original_time,
                                "candidates": list(suggestion.candidates),
                            },
                        )
                        await fb_session.commit()
                        result_card = append_reschedule_to_readiness_card(
                            result_card,
                            original_time=suggestion.original_time,
                            candidates=suggestion.candidates,
                        )

            await self.update_card(open_message_id, result_card)
            return result_card

        # --- M3c 日历忙闲冲突：点击候选时段改期（仅改当天，不改长期偏好时间） ---
        if action_id == "reschedule_today":
            reschedule_action_key = f"feishu_reschedule_action:{open_message_id}"
            raw_idx = (value or {}).get("candidate_idx")
            try:
                candidate_idx = int(raw_idx) if raw_idx is not None else -1
            except (TypeError, ValueError):
                candidate_idx = -1

            async with AsyncSessionLocal() as session:
                if await get_idempotent_response(session, reschedule_action_key) is not None:
                    return None

                cached = await get_idempotent_response(
                    session,
                    f"feishu_reschedule_candidates:{open_message_id}",
                )
                candidates = (
                    cached.get("candidates")
                    if isinstance(cached, dict) and isinstance(cached.get("candidates"), list)
                    else []
                )
                if not isinstance(cached, dict) or not (0 <= candidate_idx < len(candidates)):
                    expired_card = CoachCard(
                        title="改期建议已失效",
                        theme="orange",
                        markdown_body="该卡片的改期候选已过期，请直接查看飞书日历或等待下次提醒。",
                    )
                    await self.update_card(open_message_id, expired_card)
                    return expired_card

                chosen_time = str(candidates[candidate_idx]).strip()
                raw_date_str = str(cached.get("local_date") or "").strip()
                profile = await get_user_profile(session, user_id)
                tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                try:
                    target_d = date.fromisoformat(raw_date_str) if raw_date_str else None
                except ValueError:
                    target_d = None
                local_date = resolve_local_date(tz_name, target_d)

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=reschedule_action_key,
                    event_type="feishu_reschedule_action",
                    snapshot={
                        "action_id": action_id,
                        "local_date": local_date.isoformat(),
                        "chosen_time": chosen_time,
                    },
                )
                if not claimed:
                    await session.commit()
                    return None

                await upsert_daily_start_time_override(
                    session,
                    user_id=user_id,
                    local_date=local_date,
                    start_time=chosen_time,
                )
                await session.commit()

            moved_card = CoachCard(
                title="今日训练时间已调整",
                theme="green",
                markdown_body=(
                    f"已改到 **{chosen_time}**"
                    f"（仅调整 {local_date.isoformat()} 当天训练日程，长期偏好时间保持不变）。"
                ),
            )
            await self.update_card(open_message_id, moved_card)
            return moved_card

        # --- M3a 晚间卡片：「练完了」提交 RPE 打卡 ---
        if action_id == "evening_workout_done":
            raw_date_str = str((value or {}).get("local_date") or "").strip()
            rpe_score, errors = parse_evening_rpe_form(form_value)
            if errors or rpe_score is None:
                rpe_only = bool((value or {}).get("rpe_only", False))
                err_card = build_evening_check_card(
                    need_workout_checkin=not rpe_only,
                    rpe_only_checkin=rpe_only,
                    diet_summary=None,
                    today_focus=None,
                    local_date_str=raw_date_str,
                    errors=errors,
                )
                await self.update_card(open_message_id, err_card)
                return err_card

            async with AsyncSessionLocal() as session:
                profile = await get_user_profile(session, user_id)
                tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                target_date_opt = None
                if raw_date_str:
                    try:
                        target_date_opt = date.fromisoformat(raw_date_str)
                    except ValueError:
                        target_date_opt = None
                local_date = resolve_local_date(tz_name, target_date_opt)

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={
                        "action_id": action_id,
                        "rpe_score": rpe_score,
                        "local_date": local_date.isoformat(),
                    },
                )
                if not claimed:
                    await session.commit()
                    return None

                await ensure_user(session, user_id, is_sandbox=self.is_sandbox)
                active_plan = await get_active_plan(session, user_id)
                await merge_workout_log(
                    session,
                    user_id=user_id,
                    plan_id=active_plan.id if active_plan is not None else None,
                    day_index=local_date.isoweekday(),
                    local_date=local_date,
                    status="completed",
                    rpe_score=rpe_score,
                    sets_detail=[],
                    source="card",
                )
                await enqueue_workout_status_writeback(
                    session,
                    user_id=user_id,
                    local_date=local_date,
                    target_status="已完成",
                )
                wb_projector = getattr(self, "_workbook_projector", None)
                if wb_projector is None:
                    await enqueue_workbook_readback_day(
                        session,
                        user_id=user_id,
                        local_date=local_date,
                    )
                await session.commit()

            # 「练完了」提交后立即回读当天训练本行，合并表格中填写的组次明细（卡片 RPE 优先）
            wb_projector = getattr(self, "_workbook_projector", None)
            if wb_projector is not None:
                try:
                    async with AsyncSessionLocal() as rb_session:
                        await wb_projector.readback_day(rb_session, user_id, local_date)
                        await rb_session.commit()
                except Exception:
                    logger.warning(
                        "「练完了」后立即回读训练本失败（已忽略，不影响打卡确认）: user=%s date=%s",
                        user_id,
                        local_date.isoformat(),
                        exc_info=True,
                    )

            done_card = CoachCard(
                title="今日训练已打卡",
                theme="green",
                markdown_body=(
                    f"已完成 **{local_date.isoformat()}** 训练打卡"
                    f"（主观体感 **RPE {rpe_score}**）！\n\n"
                    "干得漂亮，记得及时补充蛋白质和水分，今晚好好休息恢复。"
                ),
            )
            await self.update_card(open_message_id, done_card)
            return done_card

        # --- M3a 晚间卡片：「今天没练」记录跳过 ---
        if action_id == "evening_workout_skipped":
            raw_date_str = str((value or {}).get("local_date") or "").strip()
            async with AsyncSessionLocal() as session:
                profile = await get_user_profile(session, user_id)
                tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                target_date_opt = None
                if raw_date_str:
                    try:
                        target_date_opt = date.fromisoformat(raw_date_str)
                    except ValueError:
                        target_date_opt = None
                local_date = resolve_local_date(tz_name, target_date_opt)

                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={
                        "action_id": action_id,
                        "local_date": local_date.isoformat(),
                    },
                )
                if not claimed:
                    await session.commit()
                    return None

                await ensure_user(session, user_id, is_sandbox=self.is_sandbox)
                active_plan = await get_active_plan(session, user_id)
                await merge_workout_log(
                    session,
                    user_id=user_id,
                    plan_id=active_plan.id if active_plan is not None else None,
                    day_index=local_date.isoweekday(),
                    local_date=local_date,
                    status="skipped",
                    rpe_score=None,
                    sets_detail=[],
                    source="card",
                )
                await enqueue_workout_status_writeback(
                    session,
                    user_id=user_id,
                    local_date=local_date,
                    target_status="跳过",
                )
                await session.commit()

            skipped_card = CoachCard(
                title="已记录今日休息",
                theme="blue",
                markdown_body=(
                    "今天没练完全没关系，已为你记录跳过，不用有任何心理负担。\n\n"
                    "早点休息把精力充回来，明天状态更好时我们再接着练！"
                ),
            )
            await self.update_card(open_message_id, skipped_card)
            return skipped_card

        # --- M4a 周日复盘卡片：「采纳」落地渐进/减载/热量调整 ---
        if action_id == "weekly_adopt":
            review_cache_key = f"feishu_weekly_review:{open_message_id}"
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id},
                )
                if not claimed:
                    await session.commit()
                    return None

                review_snapshot = await get_idempotent_response(session, review_cache_key)
                if not isinstance(review_snapshot, dict):
                    await session.commit()
                    missing_card = CoachCard(
                        title="复盘建议已过期",
                        theme="orange",
                        markdown_body="该复盘建议已过期，请等下周复盘。",
                    )
                    await self.update_card(open_message_id, missing_card)
                    return missing_card

                outcome = await adopt_weekly_review_service(
                    session,
                    user_id=user_id,
                    review_snapshot=review_snapshot,
                )
                await session.commit()

            if outcome.expired:
                confirm_card = CoachCard(
                    title="复盘建议已过期",
                    theme="orange",
                    markdown_body=outcome.summary,
                )
            elif outcome.diet_break_manual:
                confirm_card = CoachCard(
                    title="已记录 Diet Break 安排",
                    theme="orange",
                    markdown_body=outcome.summary,
                )
            elif outcome.applied:
                confirm_card = CoachCard(
                    title="已采纳周复盘建议",
                    theme="green",
                    markdown_body=outcome.summary,
                )
            else:
                confirm_card = CoachCard(
                    title="暂无法采纳复盘建议",
                    theme="orange",
                    markdown_body=outcome.summary,
                )
            await self.update_card(open_message_id, confirm_card)
            return confirm_card

        # --- M4a 周日复盘卡片：「暂不」保留当前计划 ---
        if action_id == "weekly_dismiss":
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={"action_id": action_id},
                )
                await session.commit()
                if not claimed:
                    return None

            dismiss_card = CoachCard(
                title="已保留当前计划",
                theme="blue",
                markdown_body="已保留当前计划，下周将按现有安排继续推进。",
            )
            await self.update_card(open_message_id, dismiss_card)
            return dismiss_card

        logger.warning(
            "收到未知飞书卡片动作: action_id=%s message_id=%s", action_id, open_message_id
        )
        return None

    async def handle_bot_menu_async(
        self,
        open_id: str,
        event_key: str,
        event_id: str | None = None,
    ) -> CoachCard | None:
        """处理飞书机器人自定义菜单点击事件（白名单 + 按 event_id 去重 + 路由分派）。"""
        if not is_allowed_feishu_sender(open_id, self.owner_open_id):
            logger.info("忽略非主人白名单飞书菜单事件: open_id=%s event_key=%s", open_id, event_key)
            return None

        if event_id:
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=f"feishu_menu:{event_id}",
                    event_type="feishu_menu",
                    snapshot={"open_id": open_id, "event_key": event_key},
                )
                await session.commit()
            if not claimed:
                logger.info("跳过重复飞书菜单事件: event_id=%s", event_id)
                return None

        user_id = f"feishu_{open_id}"

        if event_key == "menu_start":
            async with AsyncSessionLocal() as session:
                draft = await get_idempotent_response(session, f"feishu_onboarding_draft:{open_id}")
            if isinstance(draft, dict) and draft.get("stage") == "awaiting_parq":
                card = build_parq_card()
            else:
                prefill = await self._resolve_onboarding_prefill(open_id, user_id)
                card = build_onboarding_form_card(values=prefill)
            await self.send_card(open_id, card)
            return card

        if event_key == "menu_today_plan":
            async with AsyncSessionLocal() as session:
                active_plan = await get_active_plan(session, user_id)
                profile = await get_user_profile(session, user_id)
                if active_plan is not None and active_plan.workout_plan:
                    tz_name = (
                        profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                    )
                    local_date = resolve_local_date(tz_name)
                    effective_day = await get_effective_day(
                        session,
                        user_id,
                        local_date,
                        active_plan=active_plan,
                    )
                else:
                    local_date = None
                    effective_day = None
            if active_plan is None or not active_plan.workout_plan or local_date is None:
                prefill = await self._resolve_onboarding_prefill(open_id, user_id)
                card = build_onboarding_form_card(values=prefill)
            else:
                workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
                card = build_today_workout_card(
                    workout_plan,
                    day_index=local_date.isoweekday(),
                    local_date_str=local_date.isoformat(),
                    today_session=effective_day,
                    use_explicit_session=True,
                )
            await self.send_card(open_id, card)
            return card

        if event_key == "menu_log_meal":
            card = build_meal_guide_card()
            await self.send_card(open_id, card)
            return card

        if event_key == "menu_open_workbook":
            async with AsyncSessionLocal() as session:
                wb = await get_feishu_workbook(session, user_id)
            if wb is not None and wb.url:
                card = CoachCard(
                    title="我的多维表格「训练本」",
                    theme="green",
                    markdown_body=(
                        "点击下方按钮直接打开你的专属飞书多维表格训练本，"
                        "查看未来 14 天课表、饮食流水与身体恢复趋势。"
                    ),
                    actions=[
                        QuickAction(
                            label="打开训练本",
                            action_id="open_workbook",
                            style="primary",
                            url=wb.url,
                        )
                    ],
                )
            else:
                card = CoachCard(
                    title="多维表格「训练本」尚未创建",
                    theme="blue",
                    markdown_body=(
                        "你的专属多维表格「训练本」尚未创建，"
                        "完成建档并确认方案后会自动创建并推送打开链接。"
                    ),
                )
            await self.send_card(open_id, card)
            return card

        if event_key == "menu_sync_workbook":
            async with AsyncSessionLocal() as session:
                wb = await get_feishu_workbook(session, user_id)
                profile = await get_user_profile(session, user_id)
                tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
                local_date = resolve_local_date(tz_name)
                if wb is None:
                    card = CoachCard(
                        title="训练本尚未创建",
                        theme="blue",
                        markdown_body=(
                            "你的专属多维表格「训练本」尚未创建，"
                            "完成建档并确认方案后即可使用训练记录同步。"
                        ),
                    )
                else:
                    wb_projector = getattr(self, "_workbook_projector", None)
                    if wb_projector is not None:
                        rb_res = await wb_projector.readback_day(session, user_id, local_date)
                        await session.commit()
                        if rb_res.safety_blocked:
                            card = CoachCard(
                                title="同步完成 · 检测到安全风险",
                                theme="red",
                                markdown_body=(
                                    f"已同步 **{local_date.isoformat()}** 训练本备注，"
                                    "检测到医疗安全风险提示，请先查看上方安全卡片并暂停训练。"
                                ),
                            )
                        elif rb_res.wrote_workout_log:
                            rpe_part = (
                                f"，RPE **{rb_res.rpe_score}**"
                                if rb_res.rpe_score is not None
                                else ""
                            )
                            card = CoachCard(
                                title="已同步今日训练记录",
                                theme="green",
                                markdown_body=(
                                    f"已从训练本同步 **{local_date.isoformat()}** 训练记录："
                                    f"状态 **{rb_res.status}**，共 **{rb_res.sets_count}** 项动作"
                                    f"{rpe_part}。"
                                ),
                            )
                        else:
                            card = CoachCard(
                                title="今日训练记录已是最新",
                                theme="blue",
                                markdown_body=(
                                    f"已检查 **{local_date.isoformat()}** 训练本，"
                                    "当前暂无新增的训练记录改动。"
                                ),
                            )
                    else:
                        await enqueue_workbook_readback_day(
                            session,
                            user_id=user_id,
                            local_date=local_date,
                        )
                        await session.commit()
                        card = CoachCard(
                            title="已触发同步训练记录",
                            theme="green",
                            markdown_body=(
                                f"已将 **{local_date.isoformat()}** 的训练本回读任务加入后台队列。"
                            ),
                        )
            await self.send_card(open_id, card)
            return card

        if event_key == "menu_weekly_review":
            async with AsyncSessionLocal() as session:
                latest_review = await get_latest_weekly_review_summary(session, user_id)
                if latest_review is not None and "progression_action" in latest_review:
                    review_snapshot: dict[str, Any] | None = latest_review
                    card = build_weekly_review_card(latest_review)
                else:
                    review_snapshot = None
                    profile = await get_user_profile(session, user_id)
                    active_plan = await get_active_plan(session, user_id)
                    if profile is None or active_plan is None:
                        card = CoachCard(
                            title="暂无可复盘计划",
                            theme="blue",
                            markdown_body=(
                                "你还没有生效中的训练与饮食计划，完成建档并确认方案后，"
                                "每周日 20:00 自动推送复盘。"
                            ),
                        )
                    else:
                        card = CoachCard(
                            title="暂无本周复盘",
                            theme="blue",
                            markdown_body="当前还没有最近的周复盘记录，每周日 20:00 自动推送复盘。",
                        )

            sent_id = await self.send_card(open_id, card)
            if (
                sent_id
                and review_snapshot is not None
                and is_weekly_review_actionable(review_snapshot)
            ):
                async with AsyncSessionLocal() as cache_session:
                    await upsert_idempotent_response(
                        cache_session,
                        idempotency_key=f"feishu_weekly_review:{sent_id}",
                        event_type="feishu_weekly_review",
                        snapshot=review_snapshot,
                    )
                    await cache_session.commit()
            return card

        logger.warning("收到未知飞书菜单 event_key=%s open_id=%s", event_key, open_id)
        return None


def is_allowed_feishu_sender(open_id: str, owner_open_id: str = "") -> bool:
    """个人专属机器人白名单校验：未配置 owner_open_id 时放行，已配置时仅允许主人触发。"""
    normalized_owner = owner_open_id.strip()
    if not normalized_owner:
        return True
    return open_id == normalized_owner


def _bind_ws_event_loop() -> asyncio.AbstractEventLoop:
    """在长连接守护线程内创建独立事件循环并覆盖 lark_oapi.ws.client 模块级 loop。"""
    import lark_oapi.ws.client as ws_client_module

    new_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(new_loop)
    ws_client_module.loop = new_loop
    return new_loop


def _build_feishu_event_handler(
    loop: asyncio.AbstractEventLoop,
    adapter: FeishuChannelAdapter,
    *,
    owner_open_id: str = "",
) -> Any:
    """构造飞书长连接事件分发器（同时注册消息接收与卡片按钮回调）。"""
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        P2CardActionTriggerResponse,
    )

    effective_owner = owner_open_id or adapter.owner_open_id

    def _log_future_exception(fut: Any, *, context: str) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            logger.error(
                "飞书异步任务未捕获异常（%s）",
                context,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    def _on_im_message_receive(data: Any) -> None:
        event = data.event
        if event is None or event.sender is None or event.message is None:
            return
        sender_id = event.sender.sender_id
        open_id = sender_id.open_id if sender_id is not None else None
        message_id = event.message.message_id
        if not open_id or not message_id:
            return
        if not is_allowed_feishu_sender(open_id, effective_owner):
            logger.info("忽略非主人白名单飞书消息: open_id=%s", open_id)
            return

        msg_type = event.message.message_type or ""
        raw_content = event.message.content or ""
        text = ""
        image_key: str | None = None
        audio_file_key: str | None = None
        audio_duration_ms: int | None = None

        if msg_type == "text":
            text = extract_text_from_feishu_content(raw_content)
        elif msg_type == "image":
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict) and isinstance(parsed.get("image_key"), str):
                    image_key = parsed["image_key"]
            except json.JSONDecodeError:
                pass
        elif msg_type == "audio":
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("file_key"), str):
                        audio_file_key = parsed["file_key"]
                    raw_dur = parsed.get("duration")
                    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
                        audio_duration_ms = int(raw_dur)
            except json.JSONDecodeError:
                pass
        else:
            text = extract_text_from_feishu_content(raw_content)

        fut = asyncio.run_coroutine_threadsafe(
            adapter.handle_feishu_message_async(
                open_id=open_id,
                message_id=message_id,
                text=text,
                image_key=image_key,
                audio_file_key=audio_file_key,
                audio_duration_ms=audio_duration_ms,
            ),
            loop,
        )
        fut.add_done_callback(
            lambda f, mid=message_id: _log_future_exception(f, context=f"message:{mid}")
        )

    def _on_card_action_trigger(data: Any) -> Any:
        event = getattr(data, "event", None)
        operator = getattr(event, "operator", None)
        action = getattr(event, "action", None)
        context = getattr(event, "context", None)

        open_id = getattr(operator, "open_id", None) if operator is not None else None
        open_message_id = getattr(context, "open_message_id", None) if context is not None else None
        raw_value = getattr(action, "value", None) if action is not None else None
        value = raw_value if isinstance(raw_value, dict) else {}
        raw_form_value = getattr(action, "form_value", None) if action is not None else None
        form_value = raw_form_value if isinstance(raw_form_value, dict) else None
        action_id = str(value.get("action_id") or getattr(action, "name", None) or "").strip()

        if not open_id or not open_message_id or not action_id:
            return P2CardActionTriggerResponse()

        if not is_allowed_feishu_sender(open_id, effective_owner):
            logger.info("忽略非主人白名单飞书卡片回调: open_id=%s", open_id)
            return P2CardActionTriggerResponse(
                {"toast": {"type": "warning", "content": "无权限操作该私人教练卡片"}}
            )

        fut = asyncio.run_coroutine_threadsafe(
            adapter.handle_card_action_async(
                open_id=open_id,
                open_message_id=open_message_id,
                action_id=action_id,
                value=value,
                form_value=form_value,
            ),
            loop,
        )
        fut.add_done_callback(
            lambda f, aid=action_id, mid=open_message_id: _log_future_exception(
                f,
                context=f"card_action:{aid}:{mid}",
            )
        )
        return P2CardActionTriggerResponse(
            {"toast": {"type": "info", "content": "已收到，处理中..."}}
        )

    def _on_bot_menu(data: Any) -> None:
        event = getattr(data, "event", None)
        header = getattr(data, "header", None)
        operator = getattr(event, "operator", None)
        operator_id = getattr(operator, "operator_id", None) if operator is not None else None
        open_id = getattr(operator_id, "open_id", None) if operator_id is not None else None
        event_key = str(getattr(event, "event_key", None) or "").strip()
        event_id = getattr(header, "event_id", None) if header is not None else None

        if not open_id or not event_key:
            return
        if not is_allowed_feishu_sender(open_id, effective_owner):
            logger.info("忽略非主人白名单飞书菜单点击: open_id=%s", open_id)
            return

        fut = asyncio.run_coroutine_threadsafe(
            adapter.handle_bot_menu_async(
                open_id=open_id,
                event_key=event_key,
                event_id=event_id,
            ),
            loop,
        )
        fut.add_done_callback(
            lambda f, ek=event_key, eid=event_id: _log_future_exception(
                f,
                context=f"bot_menu:{ek}:{eid}",
            )
        )

    return (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_im_message_receive)
        .register_p2_card_action_trigger(_on_card_action_trigger)
        .register_p2_application_bot_menu_v6(_on_bot_menu)
        .build()
    )


def start_feishu_ws_thread(
    loop: asyncio.AbstractEventLoop,
    adapter: FeishuChannelAdapter,
    *,
    owner_open_id: str = "",
) -> threading.Thread:
    """在守护线程中启动飞书长连接客户端，收到消息或卡片回调毫秒级投递回 FastAPI 主事件循环。"""
    import lark_oapi as lark

    event_handler = _build_feishu_event_handler(
        loop,
        adapter,
        owner_open_id=owner_open_id,
    )

    def _run_ws_client() -> None:
        try:
            _bind_ws_event_loop()
            ws_client = lark.ws.Client(
                adapter.app_id,
                adapter._app_secret,
                event_handler=event_handler,
                log_level=lark.LogLevel.WARNING,
            )
            ws_client.start()
        except Exception:
            logger.exception("飞书长连接线程异常退出")

    thread = threading.Thread(target=_run_ws_client, name="feishu-ws-client", daemon=True)
    thread.start()
    return thread
