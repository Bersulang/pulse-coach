import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import CoachCard
from app.core.models import EventIdempotencyLog
from app.core.repository import (
    claim_idempotency_key,
    delete_projection_maps,
    get_projection_map,
    upsert_projection_map,
)

logger = logging.getLogger(__name__)

CapabilityName = Literal["calendar", "pin", "freebusy", "docs"]
CardNotifier = Callable[[str, CoachCard], Awaitable[str | None]]

ENTITY_TYPE_CAPABILITY = "capability"
TARGET_CAPABILITY = "feishu_capability"
STATUS_UNAVAILABLE = "unavailable"

# 飞书开放平台权限/能力不可用错误码（均有官方文档依据，待真机确认）：
# - 230006: IM API "Bot ability is not activated"（机器人能力未启用）
# - 99991672: 通用鉴权 "One of the following scopes is required"（应用缺少接口 scope）
# - 99991679: 通用鉴权 "Unauthorized. You do not have permission..."（缺少用户/资源授权）
# - 190007: Calendar v4 "app bot_id not found"（应用未开启机器人能力，无法以应用身份操作日历）
# - 191002: Calendar v4 HTTP 403 "no calendar access_role"（无日历访问角色权限）
# - 193002: Calendar v4 HTTP 403 "no permission to operate event"（无日程写操作权限）
# - 194002: Calendar v4 HTTP 403 "no permission to create event attendees"（无添加日程参与人权限）
# 注意：99991663（token 无效/过期）与 190002（参数错误）严禁列入，前者须走退避重试。
_CAPABILITY_ERROR_CODES: frozenset[int] = frozenset(
    {
        230006,
        99991672,
        99991679,
        190007,
        191002,
        193002,
        194002,
        1770032,
        1063001,
        1063003,
    }
)

# 权限类英文/中文明确错误短语兜底（避免单独匹配宽泛的 forbidden，待真机确认）
_PERMISSION_MSG_KEYWORDS: tuple[str, ...] = (
    "no permission",
    "permission denied",
    "not authorized",
    "lack of permission",
    "one of the following scopes is required",
    "bot ability is not activated",
    "无权限",
    "权限不足",
    "未开通",
)


class CapabilityUnavailable(Exception):
    """飞书权限未开通或租户/单聊不支持某项能力时抛出，触发优雅降级并跳过后续重试。"""

    def __init__(
        self,
        capability: CapabilityName,
        reason: str = "",
        *,
        code: int | None = None,
    ) -> None:
        super().__init__(reason or f"飞书能力不可用: {capability}")
        self.capability = capability
        self.reason = reason
        self.code = code


def is_capability_unavailable_error(code: int | None, msg: str = "") -> bool:
    """判定飞书 API 失败响应是否属于权限不足或能力不支持（而非网络/限流瞬时错误）。"""
    if code is not None and code in _CAPABILITY_ERROR_CODES:
        return True
    lowered = (msg or "").lower()
    return any(kw in lowered for kw in _PERMISSION_MSG_KEYWORDS)


async def is_capability_unavailable(
    session: AsyncSession,
    user_id: str,
    capability: CapabilityName,
) -> bool:
    """查询用户某项飞书能力是否已被标记为不可用。"""
    row = await get_projection_map(
        session,
        user_id=user_id,
        entity_type=ENTITY_TYPE_CAPABILITY,
        entity_id=capability,
        target=TARGET_CAPABILITY,
    )
    return row is not None and row.target_id == STATUS_UNAVAILABLE


async def mark_capability_unavailable(
    session: AsyncSession,
    user_id: str,
    capability: CapabilityName,
    *,
    notifier: CardNotifier | None = None,
    notice_card: CoachCard | None = None,
) -> None:
    """标记某项飞书能力不可用，并确保降级说明卡片仅向用户发送一次。"""
    await upsert_projection_map(
        session,
        user_id=user_id,
        entity_type=ENTITY_TYPE_CAPABILITY,
        entity_id=capability,
        target=TARGET_CAPABILITY,
        target_id=STATUS_UNAVAILABLE,
    )
    await session.commit()

    if notifier is None or notice_card is None:
        return

    open_id = user_id.removeprefix("feishu_")
    if not open_id:
        return

    notice_key = f"capability_notice:{user_id}:{capability}"
    claimed = await claim_idempotency_key(
        session,
        idempotency_key=notice_key,
        event_type="capability_notice",
        snapshot={"capability": capability},
    )
    await session.commit()
    if not claimed:
        return

    try:
        await notifier(open_id, notice_card)
    except Exception:
        logger.warning(
            "发送飞书能力降级说明卡片失败（已忽略）: user_id=%s capability=%s",
            user_id,
            capability,
            exc_info=True,
        )


async def clear_capability_unavailable(
    session: AsyncSession,
    user_id: str,
    capability: CapabilityName,
) -> None:
    """清除用户某项飞书能力的不可用标记（如开通权限后执行「重新同步日历」）。"""
    await delete_projection_maps(
        session,
        user_id=user_id,
        target=TARGET_CAPABILITY,
        entity_ids=[capability],
    )
    await session.execute(
        delete(EventIdempotencyLog).where(
            EventIdempotencyLog.idempotency_key == f"capability_notice:{user_id}:{capability}"
        )
    )
