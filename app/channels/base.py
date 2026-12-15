from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class QuickAction(BaseModel):
    """卡片快捷交互按钮定义（渠道无关抽象；url 非空时渲染为链接跳转按钮）。"""

    label: str
    action_id: str
    style: Literal["primary", "default", "danger"] = "default"
    payload: dict[str, Any] = Field(default_factory=dict)
    url: str | None = None


class CoachCard(BaseModel):
    """统一教练互动卡片模型（屏蔽飞书/Web 等具体渠道渲染细节）。"""

    title: str
    theme: Literal["blue", "green", "orange", "red"] = "blue"
    markdown_body: str
    actions: list[QuickAction] = Field(default_factory=list)
    body_elements: list[dict[str, Any]] | None = None


class ChannelAdapter(Protocol):
    """消息渠道适配器协议（支持飞书、Web 等多端接入）。"""

    async def send_text(self, target_id: str, text: str) -> str | None: ...

    async def send_card(self, target_id: str, card: CoachCard) -> str | None: ...

    async def update_card(self, message_id: str, card: CoachCard) -> bool: ...
