"""回归：模型超时可配置（默认 120s），主规划编排的业务异常必须写日志。"""

import logging
from typing import Any

import pytest

from app.agent.plan_session import run_plan_session
from app.common.exceptions import AppException, ErrorCode
from app.core import llm as llm_module
from app.core.config import settings
from tests.fakes.fake_llm import FakeLLMRegistry


def test_default_llm_timeout_is_long_enough_for_plan_generation() -> None:
    """整周计划的重试轮次在 DeepSeek 上实测超过 30s，默认超时需放宽。"""
    assert settings.llm_timeout_seconds >= 120
    assert settings.llm_max_retries >= 0


def test_get_llm_passes_timeout_and_retries(
    fake_llm: FakeLLMRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_timeout_seconds", 90.0)
    monkeypatch.setattr(settings, "llm_max_retries", 3)
    llm_module.get_llm(task_type="text")
    call = fake_llm.calls[-1]
    assert call["timeout_seconds"] == 90.0
    assert call["max_retries"] == 3


class _ExplodingGraph:
    async def astream(self, *_args: Any, **_kwargs: Any):
        raise AppException(ErrorCode.UPSTREAM_LLM_ERROR, "训练规划模型调用失败: Request timed out.")
        yield {}  # pragma: no cover  # 使其成为异步生成器


class _RecordingSink:
    def __init__(self) -> None:
        self.errors: list[tuple[int, str, str | None]] = []

    async def on_node_start(self, node: str) -> None: ...

    async def on_node_end(self, node: str, payload: dict[str, Any]) -> None: ...

    async def on_validation_retry(self, node: str, retry_count: int, issues: list) -> None: ...

    async def on_fallback(self, node: str, message: str) -> None: ...

    async def on_safety_blocked(self, node: str, message: str) -> None: ...

    async def on_hitl_interrupt(self, node: str, payload: dict[str, Any]) -> None: ...

    async def on_done(self, final_status: str) -> None: ...

    async def on_error(self, code: int, message: str, detail: str | None = None) -> None:
        self.errors.append((code, message, detail))


async def test_plan_session_logs_app_exception(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[tuple[str, str]] = []

    async def _fake_persist(thread_id: str, status: str) -> None:
        persisted.append((thread_id, status))

    monkeypatch.setattr("app.agent.plan_session._persist_terminal_status", _fake_persist)
    sink = _RecordingSink()

    with caplog.at_level(logging.WARNING, logger="app.agent.plan_session"):
        status = await run_plan_session(
            _ExplodingGraph(),
            thread_id="thr_log_probe",
            graph_input={},
            graph_config={},
            sink=sink,
        )

    assert status == "failed"
    assert persisted == [("thr_log_probe", "failed")]
    assert sink.errors and sink.errors[0][0] == ErrorCode.UPSTREAM_LLM_ERROR.code
    assert any(
        "thr_log_probe" in r.getMessage() and "Request timed out" in r.getMessage()
        for r in caplog.records
    )
