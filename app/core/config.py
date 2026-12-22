from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 指向项目根目录的 .env，与启动目录无关
_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


# 基础设施层，读取env环境变量，提供给llm.py使用
class Settings(BaseSettings):
    # 主模型，默认空配置防止启动报错
    llm_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-flash"
    # 单次模型调用超时（秒）与失败重试次数。生成整周训练计划的输出较长，
    # 带校验反馈的重试轮次在 DeepSeek 上实测超过 30 秒，因此默认放宽到 120 秒。
    llm_timeout_seconds: float = 120.0
    llm_max_retries: int = 1

    # 多模态模型配置，用于处理上传的饮食图片计算(不属于启动配置可以不显示提供)
    vlm_api_key: SecretStr | None = None
    vlm_base_url: str | None = None
    vlm_model: str | None = None

    # M3c 可选语音识别配置（OpenAI 兼容 /audio/transcriptions，直接上传 ogg/opus）
    asr_api_key: SecretStr | None = None
    asr_base_url: str | None = None
    asr_model: str = "whisper-1"

    # 鉴权签名密钥与 BYOK SSRF 策略（线上默认仅放行官方 Provider 白名单）
    # 未配置时 HTTP 接口拒绝签发与验证 Bearer 凭证（见 common/security.py），飞书渠道不受影响
    auth_secret_key: SecretStr = SecretStr("")
    allow_custom_byok_hosts: bool = False

    # PostgreSQL 持久化连接串（SQLAlchemy + psycopg3 异步/同步统一驱动）
    database_url: str = "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/pulse_coach"

    # Phase 3 飞书渠道长连接与定时任务心跳配置（默认空值确保本地开发与测试零阻断）
    feishu_app_id: str = ""
    feishu_app_secret: SecretStr = SecretStr("")
    feishu_owner_open_id: str = ""
    feishu_enable_ws: bool = False
    cron_secret: SecretStr = SecretStr("")

    # M2a / M2b / M4c 飞书投影（训练本 / 日历 / 置顶课表 / 云文档）与进程内 Outbox Worker 配置
    feishu_workbook_enabled: bool = True
    feishu_calendar_enabled: bool = True
    feishu_pin_enabled: bool = True
    feishu_docs_enabled: bool = True
    outbox_poll_interval_seconds: float = 5.0
    outbox_max_idle_seconds: int = 3600
    outbox_lock_timeout_seconds: int = 300
    outbox_max_attempts: int = 5

    # M4b 自由对话每日调用次数上限（按用户当地自然日计算）
    free_chat_daily_limit: int = 50

    # 指向项目根目录的 .env，与启动目录无关
    model_config = SettingsConfigDict(env_file=_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, value: object) -> object:
        """自动兼容 Neon / Render 等平台直接粘贴的 postgres:// 或 postgresql:// 连接串。"""
        if not isinstance(value, str):
            return value
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        return value

    @property
    def psycopg_dsn(self) -> str:
        """供 langgraph-checkpoint-postgres / psycopg_pool 使用的标准 libpq DSN。"""
        return self.database_url.replace("postgresql+psycopg://", "postgresql://", 1)


settings = Settings()
