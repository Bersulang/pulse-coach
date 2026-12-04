import logging
from enum import Enum
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ExceptionHandler

logger = logging.getLogger(__name__)


class ErrorCode(Enum):
    """
    所有对外报错统一在这里登记
    号段约定:1xxx 通用/请求层,2xxx 模型与基础设施
    """

    VALIDATION_ERROR = (1001, 422, "请求参数校验失败")
    INTERNAL_ERROR = (1500, 500, "服务内部错误，请稍后重试")
    LLM_NOT_CONFIGURED = (2001, 500, "检查LLM配置是否正确")

    def __init__(self, code: int, status: int, message: str):
        self.code = code
        self.status = status
        self.message = message


class AppException(Exception):
    """业务异常，任意层抛出，由全局处理器统一转换"""

    def __init__(self, error: ErrorCode, detail: str | None = None):
        self.error = error
        self.detail = detail
        super().__init__(detail or error.message)


def _body(code: int, message: str, detail: str | None = None) -> dict:
    """统一返回体结构"""
    body = {"code": code, "message": message}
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
    app.add_exception_handler(AppException, cast(ExceptionHandler, cast(object, app_exception_handler)))
    app.add_exception_handler(
        StarletteHTTPException, cast(ExceptionHandler, cast(object, http_exception_handler))
    )
    app.add_exception_handler(
        RequestValidationError, cast(ExceptionHandler, cast(object, validation_exception_handler))
    )
    app.add_exception_handler(Exception, cast(ExceptionHandler, unhandled_exception_handler))
