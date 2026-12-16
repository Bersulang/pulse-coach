import base64
import hashlib
import hmac
import ipaddress
import socket
import time
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Header, Request
from pydantic import BaseModel, ConfigDict, SecretStr

from app.common.exceptions import AppException, ErrorCode
from app.core.config import settings

# 上传图片体积上限（5MB）
MAX_IMAGE_BYTES = 5 * 1024 * 1024

# 线上公共部署默认放行的官方模型提供商 HTTPS 域名白名单（阻断 SSRF 与 DNS Rebinding）
ALLOWED_LLM_HOSTS: frozenset[str] = frozenset(
    {
        "api.openai.com",
        "api.groq.com",
        "api.deepseek.com",
        "openrouter.ai",
        "api.anthropic.com",
        "generativelanguage.googleapis.com",
        "dashscope.aliyuncs.com",
        "ark.cn-beijing.volces.com",
        "api.moonshot.cn",
        "open.bigmodel.cn",
    }
)


class RequestPrincipal(BaseModel):
    """当前请求主体（类比 Spring Security AuthenticationPrincipal）。"""

    model_config = ConfigDict(frozen=True)

    user_id: str
    is_sandbox: bool = False


class ByokCredentials(BaseModel):
    """从请求头解析并完成安全校验的 BYOK 凭证（仅驻留内存，绝不落盘）。"""

    model_config = ConfigDict(frozen=True)

    api_key: SecretStr | None = None
    base_url: str | None = None
    model: str | None = None


def _is_forbidden_ip(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_byok_base_url(
    base_url: str,
    *,
    allow_custom_hosts: bool | None = None,
) -> str:
    """校验 BYOK Base URL，防止 SSRF 与云元数据探测攻击。"""
    cleaned = base_url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme != "https" or not parsed.hostname:
        raise AppException(ErrorCode.SSRF_BLOCKED, "自定义模型端点必须为合法的 https:// 地址")
    if parsed.username or parsed.password:
        raise AppException(ErrorCode.SSRF_BLOCKED, "模型端点地址不允许包含内嵌认证信息")

    host = parsed.hostname.lower()
    custom_allowed = (
        settings.allow_custom_byok_hosts if allow_custom_hosts is None else allow_custom_hosts
    )
    if not custom_allowed:
        if host not in ALLOWED_LLM_HOSTS:
            raise AppException(
                ErrorCode.SSRF_BLOCKED,
                f"域名 {host} 不在官方模型提供商白名单内",
            )
        return cleaned

    # 自部署自定义域名模式：检查字面 IP 及 DNS 解析出的全部 IP，拦截内网/回环/云元数据网段
    try:
        if _is_forbidden_ip(host):
            raise AppException(ErrorCode.SSRF_BLOCKED, "禁止访问内网或回环地址")
    except ValueError:
        try:
            addr_infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise AppException(ErrorCode.SSRF_BLOCKED, f"无法解析域名 {host}") from exc
        for info in addr_infos:
            resolved_ip = str(info[4][0])
            if _is_forbidden_ip(resolved_ip):
                raise AppException(ErrorCode.SSRF_BLOCKED, "域名解析命中受限内网网段") from None

    return cleaned


def parse_byok_headers(
    x_llm_api_key: Annotated[str | None, Header()] = None,
    x_llm_base_url: Annotated[str | None, Header()] = None,
    x_llm_model: Annotated[str | None, Header()] = None,
) -> ByokCredentials:
    """FastAPI 依赖：解析并执行 BYOK 三元联动与 SSRF 校验。"""
    key = (x_llm_api_key or "").strip()
    url = (x_llm_base_url or "").strip()
    model = (x_llm_model or "").strip()

    if not any((key, url, model)):
        return ByokCredentials()
    if not all((key, url, model)):
        raise AppException(
            ErrorCode.INVALID_BYOK_CONFIG,
            "使用 BYOK 时必须同时传递 X-LLM-API-Key、X-LLM-Base-URL、X-LLM-Model",
        )

    safe_url = validate_byok_base_url(url)
    return ByokCredentials(api_key=SecretStr(key), base_url=safe_url, model=model)


def issue_access_token(user_id: str, ttl_seconds: int = 86400) -> str:
    """签发轻量无状态 HMAC-SHA256 访问令牌（格式：base64(user_id:exp).sig）。"""
    exp = int(time.time()) + ttl_seconds
    payload = f"{user_id}:{exp}".encode()
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    secret = settings.auth_secret_key.get_secret_value().encode("utf-8")
    sig = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_access_token(token: str) -> str:
    """验签访问令牌并返回 user_id；篡改或过期抛出 401 UNAUTHORIZED。"""
    if "." not in token:
        raise AppException(ErrorCode.UNAUTHORIZED, "无效的访问令牌格式")

    encoded, provided_sig = token.split(".", 1)
    secret = settings.auth_secret_key.get_secret_value().encode("utf-8")
    expected_sig = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AppException(ErrorCode.UNAUTHORIZED, "访问令牌签名无效")

    padded = encoded + "=" * (-len(encoded) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        user_id, exp_str = decoded.rsplit(":", 1)
        exp = int(exp_str)
    except Exception as exc:
        raise AppException(ErrorCode.UNAUTHORIZED, "访问令牌载荷损坏") from exc

    if not user_id or exp < int(time.time()):
        raise AppException(ErrorCode.UNAUTHORIZED, "访问令牌已过期")
    return user_id


def resolve_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_sandbox_mode: Annotated[str | None, Header()] = None,
    x_sandbox_session: Annotated[str | None, Header()] = None,
) -> RequestPrincipal:
    """解析请求身份：支持正式 Bearer 鉴权与官网匿名沙盒隔离模式。"""
    sandbox_requested = (x_sandbox_mode or "").strip().lower() == "true"
    if sandbox_requested or (settings.mock_mode and not authorization):
        raw_sid = (x_sandbox_session or "").strip()
        if not raw_sid:
            client_host = request.client.host if request.client else "local"
            raw_sid = hashlib.sha256(client_host.encode("utf-8")).hexdigest()[:12]
        return RequestPrincipal(user_id=f"sbx_{raw_sid}", is_sandbox=True)

    if not authorization or not authorization.startswith("Bearer "):
        raise AppException(ErrorCode.UNAUTHORIZED, "请提供有效的 Bearer 凭证或开启沙盒模式")

    token = authorization.removeprefix("Bearer ").strip()
    user_id = verify_access_token(token)
    return RequestPrincipal(user_id=user_id, is_sandbox=False)


def assert_resource_owner(owner_user_id: str, principal: RequestPrincipal) -> None:
    """防 IDOR 越权校验：禁止访问他人 thread_id / plan_id 资源。"""
    if owner_user_id != principal.user_id:
        raise AppException(ErrorCode.FORBIDDEN_RESOURCE)


def hash_webhook_token(raw_token: str) -> str:
    """计算独立 Webhook Token 的 SHA-256 哈希（数据库绝不存明文）。"""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_webhook_token(raw_token: str, stored_hash: str) -> bool:
    """常量时间比对 Webhook Token，防止时序侧信道攻击。"""
    return hmac.compare_digest(hash_webhook_token(raw_token), stored_hash)


def validate_image_upload(data: bytes) -> str:
    """校验上传图片体积与真实文件头魔数，返回受控 MIME 类型。"""
    if not data:
        raise AppException(ErrorCode.VALIDATION_ERROR, "上传图片内容为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise AppException(ErrorCode.VALIDATION_ERROR, "图片大小超过 5MB 上限")

    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"

    raise AppException(ErrorCode.VALIDATION_ERROR, "仅支持 JPEG、PNG 或 WebP 格式的真实图片")
