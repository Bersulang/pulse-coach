from pydantic_settings import BaseSettings, SettingsConfigDict

#基础设施层，读取env环境变量，提供给llm.py使用
class Settings(BaseSettings):
    llm_api_key: str
    llm_base_url: str
    llm_model: str


    #指定从根目录的.env文件加载环境变量
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

settings = Settings()