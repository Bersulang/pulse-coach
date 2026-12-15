import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.agent.graphs import build_checkpoint_serializer
from app.core.config import settings


def configure_windows_event_loop() -> None:
    """Windows 下 psycopg3 异步模式需使用 SelectorEventLoop（替代默认 Proactor）。"""
    if sys.platform == "win32":
        policy = asyncio.get_event_loop_policy()
        if not isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class Base(DeclarativeBase):
    """SQLAlchemy 2.0 声明式 ORM 基类（类比 JPA @Entity 公共基类）。"""


def create_db_engine(database_url: str | None = None) -> AsyncEngine:
    """创建 PostgreSQL 异步连接池引擎（使用 psycopg3 驱动）。"""
    return create_async_engine(
        database_url or settings.database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=10,
    )


engine: AsyncEngine = create_db_engine()
AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：提供单请求作用域的异步数据库会话。"""
    async with AsyncSessionLocal() as session:
        yield session


@asynccontextmanager
async def postgres_checkpointer(
    dsn: str | None = None,
) -> AsyncIterator[AsyncPostgresSaver]:
    """管理 LangGraph PostgreSQL Checkpointer 连接池生命周期。

    注意：langgraph-checkpoint-postgres 要求连接开启 autocommit=True 与 dict_row，
    并复用带领域模型白名单的 JsonPlusSerializer。
    """
    pool: AsyncConnectionPool = AsyncConnectionPool(
        conninfo=dsn or settings.psycopg_dsn,
        max_size=10,
        kwargs={"autocommit": True, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    await pool.open()
    try:
        saver = AsyncPostgresSaver(pool, serde=build_checkpoint_serializer())
        await saver.setup()
        yield saver
    finally:
        await pool.close()
