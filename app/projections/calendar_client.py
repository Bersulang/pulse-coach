import asyncio
from dataclasses import dataclass
from typing import Protocol

from app.projections.capabilities import CapabilityUnavailable, is_capability_unavailable_error


@dataclass(frozen=True)
class CalendarEventInput:
    """单条训练日程规格（含用户本地时区与提前 30 分钟提醒）。"""

    summary: str
    description: str
    start_timestamp: int
    end_timestamp: int
    timezone: str
    reminder_minutes: int = 30


class CalendarClient(Protocol):
    """飞书日历客户端抽象协议（真实实现基于 lark-oapi calendar.v4，测试使用内存 fake）。"""

    async def create_calendar(
        self,
        summary: str,
        *,
        description: str = "",
    ) -> str: ...

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str | None = None,
    ) -> str: ...

    async def update_event(
        self,
        calendar_id: str,
        event_id: str,
        event: CalendarEventInput,
    ) -> None: ...

    async def delete_event(
        self,
        calendar_id: str,
        event_id: str,
    ) -> None: ...

    async def add_attendee(
        self,
        calendar_id: str,
        event_id: str,
        open_id: str,
        *,
        need_notification: bool = False,
    ) -> None: ...


class FeishuCalendarClient:
    """基于 lark-oapi calendar.v4 的真实飞书日历客户端（应用身份）。"""

    def __init__(self, app_id: str, app_secret: str) -> None:
        import lark_oapi as lark

        self._client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    @staticmethod
    def _raise_for_response(action: str, response: object) -> None:
        code = getattr(response, "code", None)
        msg = str(getattr(response, "msg", "") or "")
        if is_capability_unavailable_error(code, msg):
            raise CapabilityUnavailable("calendar", f"{action}: code={code} msg={msg}", code=code)
        raise RuntimeError(f"{action}失败: code={code} msg={msg}")

    @staticmethod
    def _build_event_body(event: CalendarEventInput) -> object:
        from lark_oapi.api.calendar.v4 import CalendarEvent, Reminder, TimeInfo

        return (
            CalendarEvent.builder()
            .summary(event.summary)
            .description(event.description)
            .start_time(
                TimeInfo.builder()
                .timestamp(str(event.start_timestamp))
                .timezone(event.timezone)
                .build()
            )
            .end_time(
                TimeInfo.builder()
                .timestamp(str(event.end_timestamp))
                .timezone(event.timezone)
                .build()
            )
            .reminders([Reminder.builder().minutes(event.reminder_minutes).build()])
            .build()
        )

    def _create_calendar_sync(self, summary: str, description: str) -> str:
        from lark_oapi.api.calendar.v4 import Calendar, CreateCalendarRequest

        request = (
            CreateCalendarRequest.builder()
            .request_body(
                Calendar.builder()
                .summary(summary)
                .description(description)
                .permissions("private")
                .build()
            )
            .build()
        )
        response = self._client.calendar.v4.calendar.create(request)
        if not response.success() or response.data is None or response.data.calendar is None:
            self._raise_for_response("创建共享日历", response)
        return str(response.data.calendar.calendar_id or "")

    def _create_event_sync(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        idempotency_key: str | None,
    ) -> str:
        from lark_oapi.api.calendar.v4 import CreateCalendarEventRequest

        builder = (
            CreateCalendarEventRequest.builder()
            .calendar_id(calendar_id)
            .user_id_type("open_id")
            .request_body(self._build_event_body(event))  # type: ignore[arg-type]
        )
        if idempotency_key:
            builder = builder.idempotency_key(idempotency_key)
        response = self._client.calendar.v4.calendar_event.create(builder.build())
        if not response.success() or response.data is None or response.data.event is None:
            self._raise_for_response("创建训练日程", response)
        return str(response.data.event.event_id or "")

    def _update_event_sync(
        self,
        calendar_id: str,
        event_id: str,
        event: CalendarEventInput,
    ) -> None:
        from lark_oapi.api.calendar.v4 import PatchCalendarEventRequest

        request = (
            PatchCalendarEventRequest.builder()
            .calendar_id(calendar_id)
            .event_id(event_id)
            .user_id_type("open_id")
            .request_body(self._build_event_body(event))  # type: ignore[arg-type]
            .build()
        )
        response = self._client.calendar.v4.calendar_event.patch(request)
        if not response.success():
            self._raise_for_response("更新训练日程", response)

    def _delete_event_sync(self, calendar_id: str, event_id: str) -> None:
        from lark_oapi.api.calendar.v4 import DeleteCalendarEventRequest

        request = (
            DeleteCalendarEventRequest.builder()
            .calendar_id(calendar_id)
            .event_id(event_id)
            .need_notification("false")
            .build()
        )
        response = self._client.calendar.v4.calendar_event.delete(request)
        if not response.success():
            self._raise_for_response("删除训练日程", response)

    def _add_attendee_sync(
        self,
        calendar_id: str,
        event_id: str,
        open_id: str,
        need_notification: bool,
    ) -> None:
        from lark_oapi.api.calendar.v4 import (
            CalendarEventAttendee,
            CreateCalendarEventAttendeeRequest,
            CreateCalendarEventAttendeeRequestBody,
        )

        request = (
            CreateCalendarEventAttendeeRequest.builder()
            .calendar_id(calendar_id)
            .event_id(event_id)
            .user_id_type("open_id")
            .request_body(
                CreateCalendarEventAttendeeRequestBody.builder()
                .attendees([CalendarEventAttendee.builder().type("user").user_id(open_id).build()])
                .need_notification(need_notification)
                .build()
            )
            .build()
        )
        response = self._client.calendar.v4.calendar_event_attendee.create(request)
        if not response.success():
            self._raise_for_response("添加日程参与人", response)

    async def create_calendar(
        self,
        summary: str,
        *,
        description: str = "",
    ) -> str:
        return await asyncio.to_thread(self._create_calendar_sync, summary, description)

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        return await asyncio.to_thread(self._create_event_sync, calendar_id, event, idempotency_key)

    async def update_event(
        self,
        calendar_id: str,
        event_id: str,
        event: CalendarEventInput,
    ) -> None:
        await asyncio.to_thread(self._update_event_sync, calendar_id, event_id, event)

    async def delete_event(
        self,
        calendar_id: str,
        event_id: str,
    ) -> None:
        await asyncio.to_thread(self._delete_event_sync, calendar_id, event_id)

    async def add_attendee(
        self,
        calendar_id: str,
        event_id: str,
        open_id: str,
        *,
        need_notification: bool = False,
    ) -> None:
        await asyncio.to_thread(
            self._add_attendee_sync, calendar_id, event_id, open_id, need_notification
        )
