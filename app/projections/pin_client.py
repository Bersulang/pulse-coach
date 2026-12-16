import asyncio
from typing import Any, Protocol

from app.channels.base import CoachCard
from app.projections.capabilities import CapabilityUnavailable, is_capability_unavailable_error


class PinClient(Protocol):
    """飞书单聊置顶与发卡客户端抽象协议（真实实现基于 lark-oapi im.v1.pin）。"""

    async def send_card(self, target_id: str, card: CoachCard) -> str | None: ...

    async def pin_message(self, message_id: str) -> None: ...

    async def unpin_message(self, message_id: str) -> None: ...


class FeishuPinClient:
    """基于 FeishuChannelAdapter 与 lark-oapi im.v1.pin 的真实置顶客户端。"""

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    @staticmethod
    def _raise_for_response(action: str, response: object) -> None:
        code = getattr(response, "code", None)
        msg = str(getattr(response, "msg", "") or "")
        if is_capability_unavailable_error(code, msg):
            raise CapabilityUnavailable("pin", f"{action}: code={code} msg={msg}", code=code)
        raise RuntimeError(f"{action}失败: code={code} msg={msg}")

    def _pin_sync(self, message_id: str) -> None:
        from lark_oapi.api.im.v1 import CreatePinRequest, CreatePinRequestBody

        request = (
            CreatePinRequest.builder()
            .request_body(CreatePinRequestBody.builder().message_id(message_id).build())
            .build()
        )
        response = self._adapter._client.im.v1.pin.create(request)
        if not response.success():
            self._raise_for_response("置顶消息", response)

    def _unpin_sync(self, message_id: str) -> None:
        from lark_oapi.api.im.v1 import DeletePinRequest

        request = DeletePinRequest.builder().message_id(message_id).build()
        response = self._adapter._client.im.v1.pin.delete(request)
        if not response.success():
            self._raise_for_response("取消置顶消息", response)

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        return await self._adapter.send_card(target_id, card)

    async def pin_message(self, message_id: str) -> None:
        await asyncio.to_thread(self._pin_sync, message_id)

    async def unpin_message(self, message_id: str) -> None:
        await asyncio.to_thread(self._unpin_sync, message_id)
