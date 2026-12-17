import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.graphs import build_plan_generation_graph
from app.channels.feishu import (
    FeishuChannelAdapter,
    build_proactive_card,
    start_feishu_ws_thread,
)
from app.common.exceptions import register_exception_handlers
from app.core.config import settings
from app.core.database import configure_windows_event_loop, engine, postgres_checkpointer
from app.core.proactive import register_proactive_handlers
from app.projections.bitable_client import FeishuBitableClient
from app.projections.calendar import CalendarProjector, register_calendar_handlers
from app.projections.calendar_client import FeishuCalendarClient
from app.projections.docs import DocsProjector, register_docs_handlers
from app.projections.docs_client import FeishuDocsClient
from app.projections.outbox import OutboxWorker
from app.projections.pin import PinProjector, register_pin_handlers
from app.projections.pin_client import FeishuPinClient
from app.projections.workbook import WorkbookProjector, register_workbook_handlers
from app.routers import diet_router, plans_router, telemetry_router

configure_windows_event_loop()

# uvicorn 只为自己的 logger 配置输出；业务模块（app.*）的日志需要单独挂处理器，否则
# logger.warning / logger.exception 的排障信息不会出现在服务日志中。
_app_logger = logging.getLogger("app")
if not _app_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    _app_logger.addHandler(_handler)
    _app_logger.setLevel(logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期管理：挂载 PG Checkpointer、飞书长连接与进程内 Outbox Worker，优雅停机。"""
    outbox_worker: OutboxWorker | None = None
    async with postgres_checkpointer() as saver:
        app.state.plan_graph = build_plan_generation_graph(checkpointer=saver)
        feishu_secret = settings.feishu_app_secret.get_secret_value()
        if settings.feishu_enable_ws and settings.feishu_app_id and feishu_secret:
            adapter = FeishuChannelAdapter(
                app_id=settings.feishu_app_id,
                app_secret=feishu_secret,
                owner_open_id=settings.feishu_owner_open_id,
                plan_graph=app.state.plan_graph,
            )
            app.state.feishu_adapter = adapter
            app.state.feishu_ws_thread = start_feishu_ws_thread(
                asyncio.get_running_loop(),
                adapter,
                owner_open_id=settings.feishu_owner_open_id,
            )
            outbox_worker = OutboxWorker()
            wb_projector: WorkbookProjector | None = None
            cal_projector: CalendarProjector | None = None
            docs_projector: DocsProjector | None = None
            if settings.feishu_workbook_enabled:
                bitable_client = FeishuBitableClient(
                    app_id=settings.feishu_app_id,
                    app_secret=feishu_secret,
                )
                wb_projector = WorkbookProjector(bitable_client, notifier=adapter.send_card)
                register_workbook_handlers(outbox_worker, wb_projector)
                adapter.set_workbook_projector(wb_projector)
                app.state.workbook_projector = wb_projector
            if settings.feishu_calendar_enabled:
                cal_client = FeishuCalendarClient(
                    app_id=settings.feishu_app_id,
                    app_secret=feishu_secret,
                )
                cal_projector = CalendarProjector(cal_client, notifier=adapter.send_card)
                register_calendar_handlers(outbox_worker, cal_projector)
                adapter.set_calendar_projector(cal_projector)
                app.state.calendar_projector = cal_projector
            if settings.feishu_docs_enabled:
                docs_client = FeishuDocsClient(
                    app_id=settings.feishu_app_id,
                    app_secret=feishu_secret,
                )
                docs_projector = DocsProjector(docs_client, notifier=adapter.send_card)
                register_docs_handlers(outbox_worker, docs_projector)
                app.state.docs_projector = docs_projector

            async def _send_proactive_via_feishu(
                uid: str,
                event_type: str,
                message: str,
                payload: dict[str, object],
            ) -> str | None:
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

            register_proactive_handlers(
                outbox_worker,
                notify_fn=_send_proactive_via_feishu,
                pre_evening_readback=(
                    wb_projector.readback_day if wb_projector is not None else None
                ),
                freebusy_suggester=(
                    cal_projector.suggest_reschedule_for_day if cal_projector is not None else None
                ),
                docs_projector=docs_projector,
            )
            if settings.feishu_pin_enabled:
                pin_client = FeishuPinClient(adapter)
                pin_projector = PinProjector(pin_client)
                register_pin_handlers(outbox_worker, pin_projector)
                app.state.pin_projector = pin_projector
            outbox_worker.start()
            app.state.outbox_worker = outbox_worker
        try:
            yield
        finally:
            if outbox_worker is not None:
                await outbox_worker.stop()
    await engine.dispose()


app = FastAPI(title="Pulse-Coach API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
register_exception_handlers(app)
app.include_router(plans_router)
app.include_router(diet_router)
app.include_router(telemetry_router)


@app.get("/")
def health_check() -> dict[str, str]:
    return {"status": "ok", "message": "Pulse-Coach backend is running!"}
