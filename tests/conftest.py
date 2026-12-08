from collections.abc import AsyncIterator

import httpx
import pytest_asyncio

from app.core.database import configure_windows_event_loop
from app.main import app, lifespan

configure_windows_event_loop()


@pytest_asyncio.fixture(scope="session")
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    """启动真实 FastAPI Lifespan（挂载 Postgres Checkpointer）的集成测试客户端。"""
    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
