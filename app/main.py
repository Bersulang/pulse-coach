from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.graphs import build_plan_generation_graph
from app.common.exceptions import register_exception_handlers
from app.core.database import configure_windows_event_loop, engine, postgres_checkpointer
from app.routers import diet_router, plans_router

configure_windows_event_loop()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期管理：启动挂载 PostgreSQL Checkpointer，退出释放连接池。"""
    async with postgres_checkpointer() as saver:
        app.state.plan_graph = build_plan_generation_graph(checkpointer=saver)
        yield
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


@app.get("/")
def health_check() -> dict[str, str]:
    return {"status": "ok", "message": "Pulse-Coach backend is running!"}
