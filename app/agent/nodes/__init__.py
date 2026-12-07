from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.runnables import RunnableConfig

from app.core.llm import get_llm


def get_node_llm(
    config: RunnableConfig | None = None,
    *,
    task_type: Literal["text", "vision"] = "text",
    temperature: float = 0.2,
) -> BaseChatModel:
    """从 LangGraph RunnableConfig 解析模型实例。

    安全铁律（ADR-06）：BYOK 密钥只通过 RunnableConfig.configurable 在内存中透传，
    绝不写入 PlanGenerationState，防止 Checkpointer 将密钥落盘到 PostgreSQL。
    """
    configurable: dict[str, Any] = (config or {}).get("configurable", {})

    override = configurable.get("llm_override")
    if isinstance(override, BaseChatModel):
        return override

    return get_llm(
        task_type=task_type,
        temperature=temperature,
        api_key=configurable.get("byok_api_key"),
        base_url=configurable.get("byok_base_url"),
        model=configurable.get("byok_model"),
        use_mock=bool(configurable.get("use_mock", False)),
    )
