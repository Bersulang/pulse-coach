import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import CoachCard, QuickAction
from app.core.repository import (
    claim_idempotency_key,
    get_active_plan,
    get_feishu_workbook,
    get_idempotent_response,
    get_projection_map,
    get_user_profile,
    list_daily_session_overrides,
    resolve_effective_day_from_plan,
    resolve_local_date,
    save_idempotent_response,
    upsert_projection_map,
)
from app.projections.capabilities import (
    CapabilityUnavailable,
    is_capability_unavailable,
    mark_capability_unavailable,
)
from app.projections.outbox import OutboxWorker
from app.projections.pin_client import PinClient
from app.schemas.fitness import DailyWorkout, WorkoutPlan

logger = logging.getLogger(__name__)

TARGET_PIN = "feishu_pin"
ENTITY_TYPE_WEEKLY_PLAN = "weekly_plan"
ENTITY_ID_CURRENT = "current"

_WEEKDAY_CN: dict[int, str] = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}


def build_pin_unavailable_card() -> CoachCard:
    """单聊不支持置顶或缺少置顶权限时的降级说明卡片（仅发送一次）。"""
    return CoachCard(
        title="已切换为每周一推送本周课表",
        theme="orange",
        markdown_body=(
            "当前单聊暂不支持自动置顶消息（或尚未开通置顶权限），"
            "已自动降级为 **每周一 08:00 推送一次本周课表**，不影响训练本与日常对话。"
        ),
    )


def build_weekly_schedule_card(
    workout_plan: WorkoutPlan,
    *,
    week_start: date,
    plan_version: int,
    workbook_url: str | None = None,
    effective_days: dict[date, DailyWorkout | None] | None = None,
) -> CoachCard:
    """构建「本周课表」卡片（周一至周日，标注训练日与休息日，附训练本链接）。"""
    week_end = week_start + timedelta(days=6)
    by_weekday = {day.day_index: day for day in workout_plan.weekly_schedule}

    lines = [
        f"**周期：{week_start.isoformat()} ~ {week_end.isoformat()}（方案 v{plan_version}）**",
    ]
    for offset in range(7):
        cur = week_start + timedelta(days=offset)
        day_idx = cur.isoweekday()
        label = f"{cur.strftime('%m-%d')} {_WEEKDAY_CN[day_idx]}"
        if effective_days is not None and cur in effective_days:
            daily = effective_days[cur]
        else:
            daily = by_weekday.get(day_idx)
        if daily is None:
            lines.append(f"- **{label}**：休息恢复日")
        else:
            ex_names = "、".join(ex.name for ex in daily.exercises[:3])
            if len(daily.exercises) > 3:
                ex_names += f" 等 {len(daily.exercises)} 项"
            lines.append(f"- **{label} · {daily.focus}**：{ex_names}")

    actions: list[QuickAction] = []
    if workbook_url:
        actions.append(
            QuickAction(
                label="打开训练本",
                action_id="open_workbook",
                style="primary",
                url=workbook_url,
            )
        )

    return CoachCard(
        title=f"本周训练课表（{week_start.strftime('%m/%d')} - {week_end.strftime('%m/%d')}）",
        theme="blue",
        markdown_body="\n".join(lines),
        actions=actions,
    )


def format_iso_week(d: date) -> str:
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


class PinProjector:
    """飞书单聊本周课表置顶投影器：同周同版本幂等、先置顶新卡再取消旧置顶、不可用自动降级。"""

    def __init__(self, pin_client: PinClient) -> None:
        self._client = pin_client

    async def refresh_weekly_pin(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        trigger: str = "plan_activated",
        today_override: date | None = None,
    ) -> bool:
        """刷新本周课表置顶卡片；实际执行返回 True，幂等跳过或降级跳过返回 False。"""
        active_plan = await get_active_plan(session, user_id)
        if active_plan is None or not active_plan.workout_plan:
            return False

        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        today = resolve_local_date(tz_name, today_override)
        iso_week = format_iso_week(today)
        pin_done_key = f"pin_done:{user_id}:{iso_week}:{active_plan.plan_version}"
        pin_sent_key = f"pin_sent:{user_id}:{iso_week}:{active_plan.plan_version}"

        # 幂等保护：同一个「ISO 周 + 计划版本」只执行一次
        if await get_idempotent_response(session, pin_done_key) is not None:
            return False

        pin_unavailable = await is_capability_unavailable(session, user_id, "pin")
        if pin_unavailable and trigger != "monday_weekly":
            # 置顶不可用时方案生效不额外发卡（方案生效卡片已经足够）
            return False

        open_id = user_id.removeprefix("feishu_")
        if not open_id:
            return False

        # 若前一次尝试已成功发卡（但后续置顶因瞬时网络错误重试），直接复用该 message_id 避免刷屏
        sent_snapshot = await get_idempotent_response(session, pin_sent_key)
        if isinstance(sent_snapshot, dict) and sent_snapshot.get("message_id"):
            new_msg_id = str(sent_snapshot["message_id"])
        else:
            wb = await get_feishu_workbook(session, user_id)
            workbook_url = wb.url if (wb is not None and wb.url) else None
            week_start = today - timedelta(days=today.isoweekday() - 1)
            workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
            overrides_by_date = await list_daily_session_overrides(
                session,
                user_id,
                start_date=week_start,
                end_date=week_start + timedelta(days=6),
            )
            effective_days = {
                week_start + timedelta(days=offset): resolve_effective_day_from_plan(
                    workout_plan,
                    week_start + timedelta(days=offset),
                    overrides_by_date.get(week_start + timedelta(days=offset)),
                    active_plan_id=active_plan.id,
                )
                for offset in range(7)
            }
            card = build_weekly_schedule_card(
                workout_plan,
                week_start=week_start,
                plan_version=active_plan.plan_version,
                workbook_url=workbook_url,
                effective_days=effective_days,
            )
            sent_id = await self._client.send_card(open_id, card)
            if not sent_id:
                raise RuntimeError("发送本周课表卡片失败")
            new_msg_id = sent_id
            # 发卡成功后立即持久化并提交 pin_sent，保证任何后续失败重试绝不重复发卡
            await save_idempotent_response(
                session,
                idempotency_key=pin_sent_key,
                event_type="pin_sent",
                snapshot={"message_id": new_msg_id},
            )
            await session.commit()

        # 置顶已降级且为周一推送：只发卡不置顶
        if pin_unavailable:
            await claim_idempotency_key(
                session,
                idempotency_key=pin_done_key,
                event_type="pin_done",
                snapshot={"message_id": new_msg_id, "degraded": True},
            )
            await session.commit()
            return True

        # 正常路径：置顶已发卡片 -> 更新映射 -> 取消置顶旧卡
        try:
            await self._client.pin_message(new_msg_id)
        except CapabilityUnavailable as exc:
            logger.warning("单聊置顶能力不可用，执行优雅降级: user_id=%s err=%s", user_id, exc)
            await claim_idempotency_key(
                session,
                idempotency_key=pin_done_key,
                event_type="pin_done",
                snapshot={"message_id": new_msg_id, "degraded": True},
            )
            await mark_capability_unavailable(
                session,
                user_id,
                "pin",
                notifier=self._client.send_card,
                notice_card=build_pin_unavailable_card(),
            )
            return True

        old_row = await get_projection_map(
            session,
            user_id=user_id,
            entity_type=ENTITY_TYPE_WEEKLY_PLAN,
            entity_id=ENTITY_ID_CURRENT,
            target=TARGET_PIN,
        )
        old_msg_id = old_row.target_id if old_row is not None else None

        await upsert_projection_map(
            session,
            user_id=user_id,
            entity_type=ENTITY_TYPE_WEEKLY_PLAN,
            entity_id=ENTITY_ID_CURRENT,
            target=TARGET_PIN,
            target_id=new_msg_id,
        )
        await claim_idempotency_key(
            session,
            idempotency_key=pin_done_key,
            event_type="pin_done",
            snapshot={"message_id": new_msg_id, "degraded": False},
        )
        await session.commit()

        if old_msg_id and old_msg_id != new_msg_id:
            try:
                await self._client.unpin_message(old_msg_id)
            except CapabilityUnavailable:
                logger.warning("取消旧置顶消息时返回能力不可用（忽略）: msg_id=%s", old_msg_id)
            except Exception:
                logger.warning("取消旧置顶消息失败（忽略）: msg_id=%s", old_msg_id, exc_info=True)

        return True

    async def handle_pin_refresh_job(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
    ) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        trigger = str(payload.get("trigger") or "plan_activated")
        await self.refresh_weekly_pin(session, user_id, trigger=trigger)


def register_pin_handlers(worker: OutboxWorker, projector: PinProjector) -> None:
    """将飞书置顶本周课表任务处理器注册到 OutboxWorker。"""
    worker.register_handler("pin_refresh", projector.handle_pin_refresh_job)
