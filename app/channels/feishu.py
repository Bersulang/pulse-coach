import asyncio
import json
import logging
import re
import threading
from typing import Any

from app.agent.orchestrator import CoachReply, handle_coach_message
from app.channels.base import CoachCard, QuickAction
from app.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)

_FEISHU_MENTION_RE = re.compile(r"@(?:_user_\d+|_all)\s*")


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
        "config": {"wide_screen_mode": True},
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
        payload = reply.card_payload if isinstance(reply.card_payload, dict) else {}
        meal_type = payload.get("meal_type", "lunch")
        precision = payload.get("logging_precision", "fine")
        total_calories = payload.get("total_calories")
        confirm_payload: dict[str, Any] = {
            "meal_type": meal_type,
            "logging_precision": precision,
        }
        if total_calories is not None:
            confirm_payload["total_calories"] = total_calories

        return CoachCard(
            title="餐食热量识别预览",
            theme="blue",
            markdown_body=reply.text,
            actions=[
                QuickAction(
                    label="确认入账",
                    action_id="diet_confirm_meal",
                    style="primary",
                    payload=confirm_payload,
                ),
                QuickAction(
                    label="放弃",
                    action_id="diet_discard_meal",
                    style="default",
                    payload={"meal_type": meal_type},
                ),
            ],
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

    def __init__(self, app_id: str, app_secret: str) -> None:
        import lark_oapi as lark

        self.app_id = app_id
        self._app_secret = app_secret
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

    async def handle_feishu_message_async(
        self,
        open_id: str,
        message_id: str,
        text: str,
        image_key: str | None = None,
    ) -> CoachReply:
        """遵循 ADR-13 3 秒瞬时 ACK 铁律：先发占位卡片，再异步执行教练路由并 Patch 原卡片。"""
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
                    is_sandbox=False,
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
            await self.update_card(placeholder_id, final_card)
        else:
            await self.send_card(open_id, final_card)
        return reply


def is_allowed_feishu_sender(open_id: str, owner_open_id: str = "") -> bool:
    """个人专属机器人白名单校验：未配置 owner_open_id 时放行，已配置时仅允许主人触发。"""
    normalized_owner = owner_open_id.strip()
    if not normalized_owner:
        return True
    return open_id == normalized_owner


def start_feishu_ws_thread(
    loop: asyncio.AbstractEventLoop,
    adapter: FeishuChannelAdapter,
    *,
    owner_open_id: str = "",
) -> threading.Thread:
    """在守护线程中启动飞书长连接客户端，收到消息毫秒级投递回 FastAPI 主事件循环。"""
    import lark_oapi as lark

    def _on_im_message_receive(data: Any) -> None:
        event = data.event
        if event is None or event.sender is None or event.message is None:
            return
        sender_id = event.sender.sender_id
        open_id = sender_id.open_id if sender_id is not None else None
        message_id = event.message.message_id
        if not open_id or not message_id:
            return
        if not is_allowed_feishu_sender(open_id, owner_open_id):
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

        asyncio.run_coroutine_threadsafe(
            adapter.handle_feishu_message_async(
                open_id=open_id,
                message_id=message_id,
                text=text,
                image_key=image_key,
            ),
            loop,
        )

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_im_message_receive)
        .build()
    )

    def _run_ws_client() -> None:
        ws_client = lark.ws.Client(
            adapter.app_id,
            adapter._app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.WARNING,
        )
        ws_client.start()

    thread = threading.Thread(target=_run_ws_client, name="feishu-ws-client", daemon=True)
    thread.start()
    return thread
