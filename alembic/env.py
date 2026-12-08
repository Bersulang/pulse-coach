from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

import app.core.models  # noqa: F401 - 确保所有 ORM 表注册到 Base.metadata
from alembic import context
from app.core.config import settings
from app.core.database import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 统一从 pydantic-settings 读取连接串，避免在 alembic.ini 中硬编码密码
config.set_main_option("sqlalchemy.url", settings.database_url)
target_metadata = Base.metadata

# LangGraph Checkpointer 内部表由 AsyncPostgresSaver.setup() 托管，Alembic 不干涉
_IGNORED_TABLES = frozenset(
    {
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        "checkpoint_migrations",
    }
)


def _include_object(obj, name: str | None, type_: str, reflected: bool, compare_to) -> bool:
    if type_ == "table" and name in _IGNORED_TABLES:
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=_include_object,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=_include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
