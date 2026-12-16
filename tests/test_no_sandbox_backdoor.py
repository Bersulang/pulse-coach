"""安全回归：产品侧已移除 Mock / 沙盒演示能力，不得残留任何匿名后门或静默降级路径。"""

import httpx
import pytest
from pydantic import SecretStr

from app.common.exceptions import AppException, ErrorCode
from app.core import llm as llm_module
from app.core.config import settings

_SANDBOX_HEADERS = {"X-Sandbox-Mode": "true", "X-Sandbox-Session": "legacy_backdoor_probe"}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/v1/plans/active", None),
        ("POST", "/api/v1/chat/message", {"text": "你好"}),
        ("POST", "/api/v1/telemetry/daily-adapt", {"sleep_hours": 7.0}),
        ("GET", "/api/v1/diet/today-budget", None),
    ],
)
async def test_legacy_sandbox_headers_without_bearer_are_rejected(
    api_client: httpx.AsyncClient,
    method: str,
    path: str,
    body: dict | None,
) -> None:
    """只带旧沙盒请求头、不带 Bearer 时，任何受保护接口都必须返回 401 / 1002。"""
    resp = await api_client.request(method, path, headers=_SANDBOX_HEADERS, json=body)
    assert resp.status_code == 401
    assert resp.json()["code"] == ErrorCode.UNAUTHORIZED.code


def test_missing_llm_key_raises_instead_of_falling_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """未配置 LLM Key 时必须抛出 LLM_NOT_CONFIGURED，不得返回任何假模型。"""
    monkeypatch.setattr(settings, "llm_api_key", SecretStr(""))
    built: list[dict] = []
    monkeypatch.setattr(llm_module, "_create_chat_model", lambda **kw: built.append(kw))

    with pytest.raises(AppException) as exc_info:
        llm_module.get_llm(task_type="text")

    assert exc_info.value.error is ErrorCode.LLM_NOT_CONFIGURED
    assert built == []


def test_settings_have_no_mock_mode() -> None:
    """配置层不再存在 mock_mode 开关。"""
    assert not hasattr(settings, "mock_mode")
