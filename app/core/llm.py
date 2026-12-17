from typing import Literal

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.common.exceptions import AppException, ErrorCode
from app.core.config import settings


def _unwrap_secret(value: SecretStr | None) -> str:
    """安全解包 SecretStr，None 或纯空白统一返回空串。"""
    return value.get_secret_value().strip() if value is not None else ""


def _resolve_byok(
    api_key: str | None,
    base_url: str | None,
    model: str | None,
) -> tuple[str, str, str] | None:
    """BYOK 三元联动校验：任一参数非空时，三者必须同时提供。"""
    key = (api_key or "").strip()
    url = (base_url or "").strip()
    mdl = (model or "").strip()

    if not any((key, url, mdl)):
        return None
    if not all((key, url, mdl)):
        raise AppException(
            ErrorCode.INVALID_BYOK_CONFIG,
            "BYOK 模式下必须同时提供 api_key、base_url 和 model",
        )
    return key, url, mdl


def _create_chat_model(
    *,
    task_type: Literal["text", "vision"],
    api_key: str,
    base_url: str,
    model: str,
    temperature: float,
    timeout_seconds: float,
    max_retries: int,
) -> BaseChatModel:
    """构造真实的 OpenAI 兼容 ChatOpenAI 实例（校验通过后调用）。"""
    _ = task_type
    return ChatOpenAI(
        api_key=SecretStr(api_key),
        base_url=base_url,
        model=model,
        temperature=temperature,
        timeout=timeout_seconds,
        max_retries=max_retries,
        http_client=httpx.Client(follow_redirects=False, timeout=timeout_seconds),
        http_async_client=httpx.AsyncClient(follow_redirects=False, timeout=timeout_seconds),
    )


def get_llm(
    task_type: Literal["text", "vision"] = "text",
    temperature: float = 0.2,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> BaseChatModel:
    """统一模型工厂。

    优先级：BYOK 入参 > VLM 配置(仅 vision) > 主模型默认配置。
    安全铁律：缺 Key 时绝不静默降级，必须抛出 LLM_NOT_CONFIGURED。
    """
    byok = _resolve_byok(api_key, base_url, model)
    if byok is not None:
        resolved_key, resolved_url, resolved_model = byok
    else:
        use_vlm = task_type == "vision"
        resolved_key = (_unwrap_secret(settings.vlm_api_key) if use_vlm else "") or _unwrap_secret(
            settings.llm_api_key
        )
        resolved_url = (settings.vlm_base_url if use_vlm else None) or settings.llm_base_url
        resolved_model = (settings.vlm_model if use_vlm else None) or settings.llm_model

    if not resolved_key:
        raise AppException(ErrorCode.LLM_NOT_CONFIGURED)

    return _create_chat_model(
        task_type=task_type,
        api_key=resolved_key,
        base_url=resolved_url,
        model=resolved_model,
        temperature=temperature,
        timeout_seconds=max(5.0, float(settings.llm_timeout_seconds)),
        max_retries=max(0, int(settings.llm_max_retries)),
    )
