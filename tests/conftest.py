"""测试全局配置。

测试必须与开发者本机的真实运行环境完全隔离：
1. 使用独立的测试数据库（默认 pulse_coach_test，可用 TEST_DATABASE_URL 覆盖），
   会话开始时自动创建并迁移到最新版本，绝不读写日常使用的 pulse_coach 库；
2. 强制关闭飞书长连接与全部投影，即使 .env 中填写了真实的飞书凭证；
3. 模型调用一律替换为 tests/fakes 中的确定性假模型。

环境变量必须在任何 `app.*` 模块被导入之前设置（Settings 在导入时实例化），
因此本文件顶层只做环境准备，业务模块全部在函数内部延迟导入。
"""

import os
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/pulse_coach_test",
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["FEISHU_ENABLE_WS"] = "false"
os.environ["FEISHU_APP_ID"] = ""
os.environ["FEISHU_APP_SECRET"] = ""
os.environ["FEISHU_OWNER_OPEN_ID"] = ""
os.environ["ASR_API_KEY"] = ""
os.environ["AUTH_SECRET_KEY"] = "pytest-only-signing-secret-0123456789"


def _ensure_test_database() -> None:
    """测试库不存在时自动创建，然后迁移到最新版本。"""
    import psycopg
    from sqlalchemy.engine import make_url

    url = make_url(TEST_DATABASE_URL)
    db_name = url.database
    admin_dsn = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{db_name}"')

    from alembic.command import upgrade
    from alembic.config import Config

    upgrade(Config("alembic.ini"), "head")


def pytest_sessionstart(session: pytest.Session) -> None:
    _ensure_test_database()
    from app.core.database import configure_windows_event_loop

    configure_windows_event_loop()


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> Iterator["FakeLLMRegistry"]:  # noqa: F821
    """所有用例离线运行：配置假 Key，并把真实模型构造替换为确定性假模型。"""
    from pydantic import SecretStr

    from app.core import llm as llm_module
    from app.core.config import settings
    from tests.fakes.fake_llm import fake_llm_registry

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
    from app.common.security import issue_access_token

    return {"Authorization": f"Bearer {issue_access_token(user_id)}"}


@pytest_asyncio.fixture(scope="session")
async def api_client() -> AsyncIterator[httpx.AsyncClient]:
    """启动真实 FastAPI Lifespan（挂载 Postgres Checkpointer）的集成测试客户端。"""
    from app.main import app, lifespan

    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
