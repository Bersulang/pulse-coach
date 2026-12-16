from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr

from app.common.security import issue_access_token
from app.core import llm as llm_module
from app.core.config import settings
from app.core.database import configure_windows_event_loop
from app.main import app, lifespan
from tests.fakes.fake_llm import FakeLLMRegistry, fake_llm_registry

configure_windows_event_loop()


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeLLMRegistry]:
    """所有用例离线运行：配置假 Key，并把真实模型构造替换为确定性假模型。"""
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("test-key"))
    monkeypatch.setattr(
        llm_module,
        "_create_chat_model",
        lambda **kwargs: fake_llm_registry.create(**kwargs),
    )
    fake_llm_registry.reset()
    yield fake_llm_registry
    fake_llm_registry.reset()


def bearer_headers(user_id: str) -> dict[str, str]:
    """为指定用户签发 Bearer 凭证请求头。"""
    return {"Authorization": f"Bearer {issue_access_token(user_id)}"}


@pytest_asyncio.fixture(scope="session")
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    """启动真实 FastAPI Lifespan（挂载 Postgres Checkpointer）的集成测试客户端。"""
    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
