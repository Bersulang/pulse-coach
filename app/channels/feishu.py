import asyncio
import json
import logging
import re
import threading
from typing import Any

from app.agent.orchestrator import CoachReply, handle_coach_message
from app.channels.base import CoachCard, QuickAction
from app.core.database import AsyncSessionLocal
from app.core.diet_service import confirm_meal_service
from app.core.repository import (
    claim_idempotency_key,
    get_idempotent_response,
    save_idempotent_response,
)
from app.schemas.diet import MealConfirmRequest, MealEstimatePreview

logger = logging.getLogger(__name__)

_FEISHU_MENTION_RE = re.compile(r"@(?:_user_\d+|_all)\s*")

_READINESS_ACTION_LABELS: dict[str, str] = {
    "readiness_keep_plan": "照常练",
    "readiness_accept_deload": "接受降载",
    "readiness_active_recovery": "改主动恢复",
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
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": card.markdown_body,
        }
    ]
    for action in card.actions:
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": action.label},
                "type": action.style,
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {"action_id": action.action_id, **action.payload},
                    }
                ],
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


def _readiness_quick_actions(local_date: str | None = None) -> list[QuickAction]:
    base_payload: dict[str, Any] = {"local_date": local_date} if local_date else {}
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


def build_coach_reply_card(reply: CoachReply) -> CoachCard:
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
        lines.append(reply.text)

        actions = (
            _readiness_quick_actions(str(local_date) if local_date else None)
            if zone in ("yellow", "red")
            else []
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


def build_proactive_card(event_type: str, message: str) -> CoachCard:
    """构建主动式心跳关怀推送卡片。"""
    if event_type == "morning_readiness":
        return CoachCard(
            title="早间恢复准备度提醒",
            theme="orange",
            markdown_body=message,
            actions=_readiness_quick_actions(),
        )
    if event_type == "inactivity_care":
        return CoachCard(
            title="教练暖心问候",
            theme="green",
            markdown_body=message,
        )
    if event_type == "weekly_digest":
        return CoachCard(
            title="周级自适应复盘简报",
            theme="blue",
            markdown_body=message,
        )
    return CoachCard(
        title="Pulse-Coach 主动关怀",
        theme="blue",
        markdown_body=message,
    )


class FeishuChannelAdapter:
    """飞书渠道适配器：全异步封装 lark-oapi 同步 SDK，遵循 3 秒瞬时 ACK 铁律。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        owner_open_id: str = "",
        is_sandbox: bool = False,
    ) -> None:
        import lark_oapi as lark

        self.app_id = app_id
        self._app_secret = app_secret
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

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

    async def download_image_resource(self, message_id: str, image_key: str) -> bytes | None:
        return await asyncio.to_thread(self._download_image_sync, message_id, image_key)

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

    async def handle_feishu_message_async(
        self,
        open_id: str,
        message_id: str,
        text: str,
        image_key: str | None = None,
    ) -> CoachReply | None:
        """遵循 ADR-13 3 秒瞬时 ACK 铁律：去重 → 发占位卡 → 异步路由 → 缓存预览并 Patch 原卡。"""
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

        placeholder_id = await self.send_card(open_id, build_processing_card())
        try:
            image_bytes: bytes | None = None
            if image_key:
                image_bytes = await self.download_image_resource(message_id, image_key)

            async with AsyncSessionLocal() as session:
                reply = await handle_coach_message(
                    session,
                    user_id=f"feishu_{open_id}",
                    text=text,
                    image_bytes=image_bytes,
                    is_sandbox=self.is_sandbox,
                )
            final_card = build_coach_reply_card(reply)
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

        if placeholder_id:
            if reply.card_type == "diet_preview" and reply.card_payload:
                await self._cache_diet_preview(placeholder_id, reply.card_payload)
            await self.update_card(placeholder_id, final_card)
        else:
            sent_id = await self.send_card(open_id, final_card)
            if sent_id and reply.card_type == "diet_preview" and reply.card_payload:
                await self._cache_diet_preview(sent_id, reply.card_payload)
        return reply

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
    ) -> CoachCard | None:
        """处理飞书 Card JSON 2.0 按钮回调（白名单 + 幂等防重 + 异常兜底与可重试收口）。"""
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
    ) -> CoachCard | None:
        user_id = f"feishu_{open_id}"
        action_key = f"feishu_card_action:{open_message_id}"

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
            async with AsyncSessionLocal() as session:
                claimed = await claim_idempotency_key(
                    session,
                    idempotency_key=action_key,
                    event_type="feishu_card_action",
                    snapshot={
                        "action_id": action_id,
                        "choice": choice_label,
                        "value": value or {},
                    },
                )
                await session.commit()
            if not claimed:
                return None

            # TODO(phase3-followup): 接入准备度选择的真实调课写回语义（照常练/降载/改主动恢复），
            # 本期先记录用户选择到幂等表并收口卡片按钮。
            choice_card = CoachCard(
                title="今日准备度选择已记录",
                theme="green",
                markdown_body=f"已选择：{choice_label}",
            )
            await self.update_card(open_message_id, choice_card)
            return choice_card

        logger.warning(
            "收到未知飞书卡片动作: action_id=%s message_id=%s", action_id, open_message_id
        )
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

        if msg_type == "text":
            text = extract_text_from_feishu_content(raw_content)
        elif msg_type == "image":
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict) and isinstance(parsed.get("image_key"), str):
                    image_key = parsed["image_key"]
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
        action_id = str(value.get("action_id") or "").strip()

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

    return (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_im_message_receive)
        .register_p2_card_action_trigger(_on_card_action_trigger)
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
