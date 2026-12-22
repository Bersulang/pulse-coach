"""安全回归：未配置安全的 AUTH_SECRET_KEY 时，HTTP 凭证必须整体失效，不能使用公开的默认值。"""

import base64
import hashlib
import hmac
import time

import httpx
import pytest
from pydantic import SecretStr

from app.common.exceptions import AppException, ErrorCode
from app.common.security import issue_access_token, verify_access_token
from app.core.config import Settings, settings

_UNSAFE_SECRETS = [
    "",
    "   ",
    "short",
    "dev-only-change-me-in-production",
    "change-me-to-a-strong-random-secret",
]


def _forge_token(user_id: str, secret: str) -> str:
    payload = f"{user_id}:{int(time.time()) + 3600}".encode()
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def test_default_secret_is_empty() -> None:
    """代码内置默认值必须为空，避免公开的默认密钥可用于签名。"""
    assert Settings.model_fields["auth_secret_key"].default.get_secret_value() == ""


@pytest.mark.parametrize("secret", _UNSAFE_SECRETS)
async def test_forged_token_rejected_with_unsafe_secret(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    secret: str,
) -> None:
    """即使攻击者知道当前的弱密钥并正确签名，也必须返回 401。"""
    monkeypatch.setattr(settings, "auth_secret_key", SecretStr(secret))
    resp = await api_client.get(
        "/api/v1/plans/active",
        headers={"Authorization": f"Bearer {_forge_token('victim', secret)}"},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == ErrorCode.UNAUTHORIZED.code

    with pytest.raises(AppException):
        issue_access_token("victim")


def test_strong_secret_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置合格密钥后，签发与验证正常工作。"""
    monkeypatch.setattr(settings, "auth_secret_key", SecretStr("a-strong-random-secret-0123456789"))
    assert verify_access_token(issue_access_token("user_1")) == "user_1"
