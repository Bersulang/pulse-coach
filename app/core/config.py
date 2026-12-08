from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# 指向项目根目录的 .env，与启动目录无关
_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


# 基础设施层，读取env环境变量，提供给llm.py使用
class Settings(BaseSettings):
    # 主模型，默认空配置防止启动报错
    llm_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-flash"

    # 多模态模型配置，用于处理上传的饮食图片计算(不属于启动配置可以不显示提供)
    vlm_api_key: SecretStr | None = None
    vlm_base_url: str | None = None
    vlm_model: str | None = None

    # mock模式配置，用于网页沙盒环境
    mock_mode: bool = False

    # 鉴权签名密钥与 BYOK SSRF 策略（线上默认仅放行官方 Provider 白名单）
    auth_secret_key: SecretStr = SecretStr("dev-only-change-me-in-production")
    allow_custom_byok_hosts: bool = False

    # 指向项目根目录的 .env，与启动目录无关
    model_config = SettingsConfigDict(env_file=_ENV_FILE, env_file_encoding="utf-8", extra="ignore")


settings = Settings()
