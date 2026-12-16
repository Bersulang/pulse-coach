import httpx
from openai import AsyncOpenAI

from app.common.security import validate_byok_base_url
from app.core.config import settings

MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_AUDIO_DURATION_SECONDS = 60
MAX_AUDIO_DURATION_MS = MAX_AUDIO_DURATION_SECONDS * 1000
DEFAULT_ASR_BASE_URL = "https://api.openai.com/v1"


class AsrNotConfiguredError(RuntimeError):
    """未配置 ASR_API_KEY 时抛出，由渠道层降级为飞书内置「转文字发送」指引卡片。"""


def is_asr_configured() -> bool:
    """检查环境变量中是否已配置有效的语音转写 API Key。"""
    if settings.asr_api_key is None:
        return False
    return bool(settings.asr_api_key.get_secret_value().strip())


def validate_audio_limits(
    *,
    audio_bytes: bytes | None = None,
    duration_ms: int | None = None,
) -> str | None:
    """校验语音时长（≤60s）与体积（≤10MB）；超限时返回面向用户的礼貌提示，合规返回 None。"""
    if duration_ms is not None and duration_ms > MAX_AUDIO_DURATION_MS:
        return (
            f"这条语音超过 {MAX_AUDIO_DURATION_SECONDS} 秒上限，"
            "请分段发送短语音或直接输入文字告诉我。"
        )
    if audio_bytes is not None:
        if not audio_bytes:
            return "未获取到有效的语音内容，请重试或直接发文字告诉我。"
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            return "这条语音文件超过 10MB 上限，请缩短录音时长或直接发文字告诉我。"
    return None


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str = "voice.ogg",
    mime_type: str = "audio/ogg",
) -> str:
    """调用 OpenAI 兼容 `/audio/transcriptions` 接口直传 ogg 音频（强校验 SSRF 白名单）。"""
    api_key = settings.asr_api_key.get_secret_value().strip() if settings.asr_api_key else ""
    if not api_key:
        raise AsrNotConfiguredError("未配置 ASR_API_KEY")

    raw_base_url = (settings.asr_base_url or "").strip() or DEFAULT_ASR_BASE_URL
    safe_base_url = validate_byok_base_url(raw_base_url)
    model = (settings.asr_model or "").strip() or "whisper-1"

    async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as http_client:
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=safe_base_url,
            timeout=30.0,
            http_client=http_client,
        )
        result = await client.audio.transcriptions.create(
            model=model,
            file=(filename, audio_bytes, mime_type),
        )
    text = getattr(result, "text", None)
    return str(text).strip() if isinstance(text, str) else ""
