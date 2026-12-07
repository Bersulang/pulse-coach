import logging
from enum import Enum
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ExceptionHandler

logger = logging.getLogger(__name__)


class ErrorCode(Enum):
    """全局对外错误码登记表。

    号段约定：
    - 1xxx：请求校验、认证鉴权、限流与并发冲突
    - 2xxx：LLM/VLM 模型、BYOK 与基础设施故障
    - 3xxx：领域业务规则与医疗安全熔断拦截
    """

    # 1xxx：请求、鉴权与并发层
    VALIDATION_ERROR = (1001, 422, "请求参数校验失败")
    UNAUTHORIZED = (1002, 401, "未认证或凭证已失效")
    FORBIDDEN_RESOURCE = (1003, 403, "无权访问该资源")
    RATE_LIMITED = (1004, 429, "请求过于频繁，请稍后重试")
    PLAN_VERSION_CONFLICT = (1009, 409, "计划已被更新，请刷新后重试")
    INTERNAL_ERROR = (1500, 500, "服务内部错误，请稍后重试")

    # 2xxx：模型与基础设施层
    LLM_NOT_CONFIGURED = (2001, 500, "未配置可用的 LLM 密钥，请检查服务端配置或提供 BYOK 参数")
    INVALID_BYOK_CONFIG = (2002, 400, "自定义模型配置不完整或不合法")
    SSRF_BLOCKED = (2003, 400, "非法的外部模型端点地址")
    UPSTREAM_LLM_ERROR = (2004, 502, "上游模型服务调用失败，请稍后重试")

    # 3xxx：领域业务与医疗安全拦截层
    MEDICAL_TRIAGE_BLOCKED = (3001, 422, "检测到高危健康风险信号，请先咨询执业医师")
    EMPTY_SAFE_EXERCISE_POOL = (3002, 422, "当前伤病与器材组合下无安全可用动作，建议线下康复评估")

    def __init__(self, code: int, status: int, message: str):
        self.code = code
        self.status = status
        self.message = message


class AppException(Exception):
    """业务异常，任意层抛出，由全局处理器统一转换。"""

    def __init__(self, error: ErrorCode, detail: str | None = None):
        self.error = error
        self.detail = detail
        super().__init__(detail or error.message)


def _body(code: int, message: str, detail: str | None = None) -> dict[str, Any]:
    """构造统一错误响应体。"""
    body: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
        body["detail"] = detail
    return body


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    """全局异常处理器,捕获AppException并返回统一格式"""
    if exc.error.status >= 500:
        logger.warning("业务异常 [%s]: %s", exc.error.code, exc.detail or exc.error.message)
    return JSONResponse(
        status_code=exc.error.status,
        content=_body(code=exc.error.code, message=exc.error.message, detail=exc.detail),
    )


_HTTP_MESSAGES = {
    400: "请求不合法",
    401: "未认证",
    403: "无权限",
    404: "资源不存在",
    405: "请求方法不允许",
    429: "请求过于频繁",
}


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """框架 HTTPException(404/405/手抛): 统一格式, 文案按状态码查表"""
    message = _HTTP_MESSAGES.get(exc.status_code, "请求失败")
    detail = str(exc.detail) if exc.detail is not None else None
    return JSONResponse(
        status_code=exc.status_code,
        content=_body(exc.status_code, message, detail),
    )


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Pydantic 参数校验失败: 把嵌套报错压成一行可读文本"""
    detail = "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
    )
    return JSONResponse(
        status_code=ErrorCode.VALIDATION_ERROR.status,
        content=_body(
            ErrorCode.VALIDATION_ERROR.code,
            ErrorCode.VALIDATION_ERROR.message,
            detail,
        ),
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底: 堆栈只进日志, 响应不泄露内部细节"""
    logger.error("未处理异常: %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(
        status_code=ErrorCode.INTERNAL_ERROR.status,
        content=_body(ErrorCode.INTERNAL_ERROR.code, ErrorCode.INTERNAL_ERROR.message),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """在 main.py 中调用一次，注册全部异常处理器"""
    # 处理器按异常精确收窄了参数类型，注册时 cast 放宽到框架要求的签名（运行时为空操作）
    app.add_exception_handler(
        AppException, cast(ExceptionHandler, cast(object, app_exception_handler))
    )
    app.add_exception_handler(
        StarletteHTTPException, cast(ExceptionHandler, cast(object, http_exception_handler))
    )
    app.add_exception_handler(
        RequestValidationError, cast(ExceptionHandler, cast(object, validation_exception_handler))
    )
    app.add_exception_handler(Exception, cast(ExceptionHandler, unhandled_exception_handler))
