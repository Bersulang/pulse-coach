# Pulse-Coach 零成本部署镜像（原生兼容 Hugging Face Spaces Free Docker 2C/16G 与任意 Docker 宿主）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PORT=7860

# 安装官方 uv 二进制（用于按 uv.lock 确定性安装生产依赖）
COPY --from=ghcr.io/astral-sh/uv:0.7.12 /uv /uvx /usr/local/bin/

# Hugging Face Spaces 规范：使用非 root 用户（UID 1000）运行容器进程
RUN useradd -m -u 1000 appuser
WORKDIR /app

# 优先拷贝依赖清单以充分利用 Docker 分层缓存
COPY --chown=appuser:appuser pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project \
    && chown -R appuser:appuser /app/.venv

# 拷贝应用源码、静态知识库与数据库迁移脚本
COPY --chown=appuser:appuser alembic.ini ./
COPY --chown=appuser:appuser alembic ./alembic
COPY --chown=appuser:appuser data ./data
COPY --chown=appuser:appuser app ./app

ENV PATH="/app/.venv/bin:${PATH}"
USER appuser

EXPOSE 7860

# 启动前自动执行幂等数据库迁移，随后以单进程常驻运行（同时承载 HTTP API 与飞书长连接守护线程）
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
