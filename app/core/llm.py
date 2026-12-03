from typing import Literal

from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.common.exceptions import AppException, ErrorCode
from app.core.config import settings


# 基础设施层，发起模型调用
def get_llm(
    task_type: Literal["text", "vision"] = "text",
    temperature: float = 0.2,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> ChatOpenAI:
    use_vlm = task_type == "vision"
    resolved_key = api_key or (settings.vlm_api_key if use_vlm else None) or settings.llm_api_key
    resolved_url = base_url or (settings.vlm_base_url if use_vlm else None) or settings.llm_base_url
    resolved_model = model or (settings.vlm_model if use_vlm else None) or settings.llm_model

    if not resolved_key:
        raise AppException(ErrorCode.LLM_NOT_CONFIGURED)

    return ChatOpenAI(
        api_key=SecretStr(resolved_key),
        base_url=resolved_url,
        model=resolved_model,
        temperature=temperature,
        timeout=30.0,
        max_retries=2,
    )
