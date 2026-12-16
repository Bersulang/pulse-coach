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
        await _comment_checkpoint_tables(pool)
        yield saver
    finally:
        await pool.close()


# LangGraph checkpoint 表由 AsyncPostgresSaver.setup() 在启动时创建，不经过 Alembic，
# 因此在 setup() 之后补写注释（COMMENT ON 幂等，每次启动重复执行无副作用）。
_CHECKPOINT_TABLE_COMMENTS: dict[str, tuple[str, dict[str, str]]] = {
    "checkpoints": (
        "LangGraph 编排图状态快照：计划生成在等待你确认（interrupt）时，"
        "图的完整状态保存在这里，服务重启后可以继续",
        {
            "thread_id": "会话 ID（对应 thread_runs.thread_id）",
            "checkpoint_ns": "子图命名空间（主图为空字符串）",
            "checkpoint_id": "快照 ID（按时间递增）",
            "parent_checkpoint_id": "上一个快照 ID，用于回溯",
            "type": "序列化格式",
            "checkpoint": "快照内容 JSON（各通道版本与小体积状态值）",
            "metadata": "快照元数据 JSON（触发来源、步骤序号、写入节点等）",
        },
    ),
    "checkpoint_blobs": (
        "LangGraph 大体积状态值：快照中较大的通道值（如生成的训练与饮食方案）以二进制单独存储",
        {
            "thread_id": "会话 ID",
            "checkpoint_ns": "子图命名空间",
            "channel": "状态通道名（对应 PlanGenerationState 的字段）",
            "version": "通道版本号",
            "type": "序列化格式",
            "blob": "序列化后的通道值（二进制）",
        },
    ),
    "checkpoint_writes": (
        "LangGraph 节点待提交写入：节点执行中产生、尚未合并进快照的写入，用于故障恢复与中断续跑",
        {
            "thread_id": "会话 ID",
            "checkpoint_ns": "子图命名空间",
            "checkpoint_id": "所属快照 ID",
            "task_id": "产生写入的任务 ID",
            "idx": "该任务内的写入序号",
            "channel": "写入的状态通道名",
            "type": "序列化格式",
            "blob": "序列化后的写入值（二进制）",
            "task_path": "任务在图中的路径",
        },
    ),
    "checkpoint_migrations": (
        "LangGraph checkpoint 表结构迁移记录"
        "（由 langgraph-checkpoint-postgres 自动维护，勿手动修改）",
        {"v": "已执行的迁移序号"},
    ),
}


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def _comment_checkpoint_tables(pool: AsyncConnectionPool) -> None:
    """为 LangGraph checkpoint 表补写中文注释（表不存在时跳过对应语句）。"""
    async with pool.connection() as conn:
        for table, (table_comment, columns) in _CHECKPOINT_TABLE_COMMENTS.items():
            row = await conn.execute("SELECT to_regclass(%s) AS reg", (f"public.{table}",))
            found = await row.fetchone()
            if not found or found["reg"] is None:
                continue
            await conn.execute(f'COMMENT ON TABLE "{table}" IS {_sql_literal(table_comment)}')
            for column, comment in columns.items():
                await conn.execute(
                    f'COMMENT ON COLUMN "{table}"."{column}" IS {_sql_literal(comment)}'
                )
