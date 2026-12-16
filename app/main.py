import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.graphs import build_plan_generation_graph
from app.channels.feishu import FeishuChannelAdapter, start_feishu_ws_thread
from app.common.exceptions import register_exception_handlers
from app.core.config import settings
from app.core.database import configure_windows_event_loop, engine, postgres_checkpointer
from app.projections.bitable_client import FeishuBitableClient
from app.projections.calendar import CalendarProjector, register_calendar_handlers
from app.projections.calendar_client import FeishuCalendarClient
from app.projections.outbox import OutboxWorker
from app.projections.pin import PinProjector, register_pin_handlers
from app.projections.pin_client import FeishuPinClient
from app.projections.workbook import WorkbookProjector, register_workbook_handlers
from app.routers import diet_router, plans_router, telemetry_router

configure_windows_event_loop()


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
            any_projection_enabled = (
                settings.feishu_workbook_enabled
                or settings.feishu_calendar_enabled
                or settings.feishu_pin_enabled
            )
            if any_projection_enabled:
                outbox_worker = OutboxWorker()
                if settings.feishu_workbook_enabled:
                    bitable_client = FeishuBitableClient(
                        app_id=settings.feishu_app_id,
                        app_secret=feishu_secret,
                    )
                    wb_projector = WorkbookProjector(bitable_client, notifier=adapter.send_card)
                    register_workbook_handlers(outbox_worker, wb_projector)
                    app.state.workbook_projector = wb_projector
                if settings.feishu_calendar_enabled:
                    cal_client = FeishuCalendarClient(
                        app_id=settings.feishu_app_id,
                        app_secret=feishu_secret,
                    )
                    cal_projector = CalendarProjector(cal_client, notifier=adapter.send_card)
                    register_calendar_handlers(outbox_worker, cal_projector)
                    app.state.calendar_projector = cal_projector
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
