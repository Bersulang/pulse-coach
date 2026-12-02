from langchain_openai import ChatOpenAI
from app.core.config import settings

#基础设施层，发起模型调用
def get_llm(temperature: float = 0.2) -> ChatOpenAI:
    return ChatOpenAI(
        api_key = settings.llm_api_key,
        base_url = settings.llm_base_url,
        model_name = settings.llm_model,
        temperature = temperature,
    )
