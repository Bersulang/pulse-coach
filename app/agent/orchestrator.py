import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.vision_diet import evaluate_daily_budget
from app.common.security import ByokCredentials, validate_image_upload
from app.core.daily_adapt import run_daily_adapt_service
from app.core.free_chat import (
    FREE_CHAT_DEFAULT_THROTTLE_SECONDS,
    FREE_CHAT_ERROR_TEXT,
    run_free_chat_turn,
)
from app.core.llm import get_llm
from app.core.repository import (
    add_coach_memory,
    ensure_user,
    get_active_plan,
    get_daily_diet_logs,
    get_user_profile,
    mark_safety_blocked_day,
    resolve_local_date,
)
from app.schemas.fitness import MealType
from app.schemas.telemetry import BiometricInput, MemoryCategory
from app.tools.diet_vision import analyze_meal_photo, estimate_rough_meal_text
from app.tools.safety import evaluate_safety_triage

_TELEMETRY_PREFIX = re.compile(r"^#telemetry(?:\s+|$)", re.IGNORECASE)
_KV_FIELD_ALIASES: dict[str, str] = {
    "sleep": "sleep_hours",
    "sleep_hours": "sleep_hours",
    "weight": "weight_kg",
    "weight_kg": "weight_kg",
    "hrv": "hrv",
    "rhr": "rhr",
    "source": "source",
    "local_date": "local_date",
    "subjective_sleep_score": "subjective_sleep_score",
    "subjective_energy": "subjective_energy",
    "complaint_text": "complaint_text",
}

logger = logging.getLogger(__name__)

_BUDGET_KEYWORDS = ("还能吃", "剩余热量", "剩余", "预算", "吃了多少", "摄入多少", "卡路里多少")
_MEMORY_KEYWORDS = ("记住", "讨厌吃", "不爱吃", "不喜欢吃", "加班")
_FATIGUE_KEYWORDS = (
    "累",
    "没睡好",
    "酸痛",
    "疲惫",
    "膝盖痛",
    "膝盖疼",
    "膝盖酸",
    "膝盖不适",
    "膝盖不舒服",
    "腰酸",
)
_HELP_KEYWORDS = ("帮助", "怎么用", "使用说明", "功能")
_ROUGH_DIET_KEYWORDS = (
    "吃了",
    "喝了",
    "刚吃",
    "刚喝",
    "早餐吃",
    "早饭吃",
    "午餐吃",
    "午饭吃",
    "晚餐吃",
    "晚饭吃",
    "加餐吃",
    "夜宵吃",
    "点了外卖",
)
_ROUGH_DIET_MEAL_RE = re.compile(
    r"(?:早餐|早饭|午餐|午饭|晚餐|晚饭|加餐|夜宵|中午|晚上|早上).{0,6}(?:吃|喝)"
)


def _is_budget_query(text: str) -> bool:
    return any(kw in text for kw in _BUDGET_KEYWORDS)


def _is_rough_diet_text(text: str) -> bool:
    if _is_budget_query(text):
        return False
    return any(kw in text for kw in _ROUGH_DIET_KEYWORDS) or bool(_ROUGH_DIET_MEAL_RE.search(text))


def _is_help_request(text: str) -> bool:
    lowered = text.strip().lower()
    if not lowered or lowered in {"help", "/help", "?", "？"}:
        return True
    return any(kw in lowered for kw in _HELP_KEYWORDS)


_HELP_TEXT = (
    "我是 Pulse-Coach 私人教练，你可以直接在这里发给我：\n"
    "1. 发送餐食照片或营养成分表：自动识别并估算热量与三大营养素\n"
    "2. 发送体征指令：如 `#telemetry sleep=6.5 hrv=42 rhr=64 weight=75.2` 动态调课\n"
    "3. 查询饮食预算：如「今天还能吃多少」「剩余热量」\n"
    "4. 沉淀长期偏好：如「记住我不爱吃香菜」「最近经常加班」\n"
    "5. 反馈身体体感：如「今天没睡好有点累」「腿有点酸痛」触发温柔降载"
)


class CoachReply(BaseModel):
    """统一单聊天窗口路由响应（适配飞书卡片与 Web 对话流）。"""

    intent: Literal[
        "safety_blocked",
        "telemetry",
        "diet_photo",
        "diet_rough",
        "budget_query",
        "memory_saved",
        "free_chat",
        "help",
    ]
    text: str
    card_type: Literal["none", "readiness", "diet_preview", "budget"] = "none"
    card_payload: dict[str, Any] = Field(default_factory=dict)


def parse_telemetry_command(text: str) -> BiometricInput | None:
    """解析 `#telemetry` 体征上报指令（支持 JSON 载荷与 key=value 简洁写法）。"""
    stripped = text.strip()
    match = _TELEMETRY_PREFIX.match(stripped)
    if match is None:
        return None

    payload_str = stripped[match.end() :].strip()
    if not payload_str:
        return None

    raw_data: dict[str, Any]
    if payload_str.startswith("{"):
        try:
            loaded = json.loads(payload_str)
        except json.JSONDecodeError:
            return None
        if not isinstance(loaded, dict) or not loaded:
            return None
        raw_data = {}
        for key, value in loaded.items():
            norm_key = _KV_FIELD_ALIASES.get(str(key).strip().lower(), str(key).strip())
            raw_data[norm_key] = value
    else:
        tokens = [tok for tok in re.split(r"[\s,，]+", payload_str) if tok]
        if not tokens:
            return None
        raw_data = {}
        for token in tokens:
            if "=" not in token:
                return None
            raw_key, raw_val = token.split("=", 1)
            mapped_key = _KV_FIELD_ALIASES.get(raw_key.strip().lower())
            if mapped_key is None or not raw_val.strip():
                return None
            raw_data[mapped_key] = raw_val.strip()

    if not raw_data:
        return None

    raw_data.setdefault("source", "apple_watch")
    try:
        return BiometricInput.model_validate(raw_data)
    except ValidationError:
        return None


def _build_text_llm(
    *,
    is_sandbox: bool,
    byok: ByokCredentials | None,
) -> BaseChatModel:
    if is_sandbox:
        return get_llm(task_type="text", use_mock=True)
    creds = byok or ByokCredentials()
    return get_llm(
        task_type="text",
        api_key=creds.api_key.get_secret_value() if creds.api_key else None,
        base_url=creds.base_url,
        model=creds.model,
    )


def _build_vlm(
    *,
    is_sandbox: bool,
    byok: ByokCredentials | None,
) -> BaseChatModel:
    if is_sandbox:
        return get_llm(task_type="vision", use_mock=True)
    creds = byok or ByokCredentials()
    return get_llm(
        task_type="vision",
        api_key=creds.api_key.get_secret_value() if creds.api_key is not None else None,
        base_url=creds.base_url,
        model=creds.model,
        use_mock=False,
    )


def _infer_meal_type(text: str, timezone_name: str) -> MealType:
    if any(k in text for k in ("早餐", "早饭")):
        return "breakfast"
    if any(k in text for k in ("午餐", "午饭", "中饭")):
        return "lunch"
    if any(k in text for k in ("晚餐", "晚饭")):
        return "dinner"
    if any(k in text for k in ("加餐", "夜宵", "零食", "下午茶")):
        return "snack"

    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        tz = ZoneInfo("Asia/Shanghai")
    hour = datetime.now(UTC).astimezone(tz).hour
    if hour < 10:
        return "breakfast"
    if hour < 15:
        return "lunch"
    if hour < 21:
        return "dinner"
    return "snack"


def _classify_memory_category(text: str) -> MemoryCategory:
    if any(k in text for k in ("讨厌吃", "不爱吃", "不喜欢吃", "过敏", "忌口", "爱吃")):
        return "food_preference"
    if any(k in text for k in ("加班", "出差", "熬夜", "早起", "晚睡", "作息", "时间")):
        return "schedule_habit"
    if any(k in text for k in ("伤", "痛", "膝盖", "腰")):
        return "injury_note"
    if any(k in text for k in ("语气", "严格", "温柔", "简洁")):
        return "tone_preference"
    return "general"


async def _run_daily_telemetry_flow(
    session: AsyncSession,
    *,
    user_id: str,
    bio: BiometricInput,
    is_sandbox: bool,
) -> CoachReply:
    """公共日级体征评估与按日覆盖落库流程（严禁改写周模板）。"""
    daily_res = await run_daily_adapt_service(
        session,
        user_id=user_id,
        is_sandbox=is_sandbox,
        bio=bio,
        override_source="readiness_auto",
    )
    if daily_res.safety_blocked:
        return CoachReply(
            intent="safety_blocked",
            text=daily_res.safety_message or daily_res.adjustment_summary,
        )
    return CoachReply(
        intent="telemetry",
        text=daily_res.adjustment_summary,
        card_type="readiness",
        card_payload=daily_res.model_dump(mode="json"),
    )


async def handle_coach_message(
    session: AsyncSession,
    *,
    user_id: str,
    text: str = "",
    image_bytes: bytes | None = None,
    is_sandbox: bool = False,
    byok: ByokCredentials | None = None,
    on_stream_update: Callable[[str], Awaitable[None]] | None = None,
    stream_throttle_seconds: float = FREE_CHAT_DEFAULT_THROTTLE_SECONDS,
    chat_llm: BaseChatModel | None = None,
) -> CoachReply:
    """统一单聊天窗口路由器：安全前置 → 体征指令 → 识图 → 预算/记忆/疲劳/粗记 → 自由对话 → 帮助。"""
    # Step 1 (0 Token): 永远优先执行医疗安全分诊闸门，并持久化当日熔断标记
    triage = evaluate_safety_triage(raw_text=text)
    if triage.blocked:
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        local_date = resolve_local_date(tz_name)
        await mark_safety_blocked_day(
            session,
            user_id=user_id,
            local_date=local_date,
            message=triage.message or "检测到运动医疗高危风险，请先停止训练并咨询医生。",
        )
        await session.commit()
        return CoachReply(intent="safety_blocked", text=triage.message or "")

    stripped = text.strip()

    # Step 2: #telemetry 体征指令（支持 JSON 与 key=value）
    if stripped.lower().startswith("#telemetry"):
        bio = parse_telemetry_command(stripped)
        if bio is None:
            return CoachReply(
                intent="telemetry",
                text=(
                    "体征指令格式无法识别，请使用以下任一格式：\n"
                    "- `#telemetry sleep=6.5 hrv=42 rhr=64 weight=75.2`\n"
                    '- `#telemetry {"sleep_hours": 6.5, "hrv": 42, "rhr": 64, "weight_kg": 75.2}`'
                ),
            )
        return await _run_daily_telemetry_flow(
            session,
            user_id=user_id,
            bio=bio,
            is_sandbox=is_sandbox,
        )

    # Step 3: 餐食照片 / 营养成分表多模态识图预览
    if image_bytes is not None:
        mime_type = validate_image_upload(image_bytes)
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        meal_type = _infer_meal_type(stripped, tz_name)
        vlm = _build_vlm(is_sandbox=is_sandbox, byok=byok)
        preview = await analyze_meal_photo(image_bytes, mime_type, meal_type, vlm)
        summary_text = (
            f"已识别本餐约 {preview.total_calories:.0f} kcal"
            f"（蛋白 {preview.total_protein_g:.1f}g / 碳水 {preview.total_carbs_g:.1f}g / "
            f"脂肪 {preview.total_fat_g:.1f}g），请确认明细后入账。"
        )
        return CoachReply(
            intent="diet_photo",
            text=summary_text,
            card_type="diet_preview",
            card_payload=preview.model_dump(mode="json"),
        )

    # Step 4.1: 今日饮食预算查询（严格避开「今天吃了一碗牛肉面」等记餐语句）
    if _is_budget_query(stripped):
        profile = await get_user_profile(session, user_id)
        active_plan = await get_active_plan(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        local_date = resolve_local_date(tz_name)
        daily_logs = await get_daily_diet_logs(session, user_id, local_date)
        budget, _ = evaluate_daily_budget(
            local_date=local_date,
            timezone_name=tz_name,
            daily_logs=daily_logs,
            active_plan=active_plan,
        )
        if budget.budget_status == "no_plan":
            budget_text = (
                f"今日已记录摄入 {budget.consumed_calories:.0f} kcal"
                f"（蛋白 {budget.consumed_protein_g:.1f}g），"
                "当前尚未激活饮食计划，暂无法计算剩余预算。"
            )
        else:
            budget_text = (
                f"今日目标 {budget.target_calories:.0f} kcal，"
                f"已摄入 {budget.consumed_calories:.0f} kcal，"
                f"剩余 {budget.remaining_calories:.0f} kcal"
                f"（剩余蛋白 {budget.remaining_protein_g:.1f}g）。"
            )
        return CoachReply(
            intent="budget_query",
            text=budget_text,
            card_type="budget",
            card_payload=budget.model_dump(mode="json"),
        )

    # Step 4.2: 长期偏好记忆沉淀
    if any(kw in stripped for kw in _MEMORY_KEYWORDS):
        category = _classify_memory_category(stripped)
        await ensure_user(session, user_id, is_sandbox=is_sandbox)
        mem = await add_coach_memory(
            session,
            user_id=user_id,
            category=category,
            content=stripped,
            confidence="high",
        )
        await session.commit()
        mem_reply = (
            f"已为你记录长期偏好（{mem.category}）：「{mem.content}」，"
            "后续自由对话和重新生成计划时会参考你的偏好。"
        )
        if "过敏" in stripped:
            mem_reply += "\n\n提示：过敏信息请在建档表单的过敏原中填写，才会被严格排除。"
        return CoachReply(
            intent="memory_saved",
            text=mem_reply,
        )

    # Step 4.3: 自然语言疲劳 / 酸痛主诉 → 触发日级恢复评估与调课
    if any(kw in stripped for kw in _FATIGUE_KEYWORDS):
        bio = BiometricInput(source="nlp_inferred", complaint_text=stripped)
        return await _run_daily_telemetry_flow(
            session,
            user_id=user_id,
            bio=bio,
            is_sandbox=is_sandbox,
        )

    # Step 4.4: 自然语言粗记饮食（文本与语音转写共用，复用「确认入账 / 放弃」卡片链路）
    if _is_rough_diet_text(stripped):
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        meal_type = _infer_meal_type(stripped, tz_name)
        llm = _build_text_llm(is_sandbox=is_sandbox, byok=byok)
        preview = await estimate_rough_meal_text(stripped, meal_type, llm)
        summary_text = (
            f"已粗略估算本餐约 {preview.total_calories:.0f} kcal"
            f"（蛋白 {preview.total_protein_g:.1f}g / 碳水 {preview.total_carbs_g:.1f}g / "
            f"脂肪 {preview.total_fat_g:.1f}g），请确认明细后入账。"
        )
        return CoachReply(
            intent="diet_rough",
            text=summary_text,
            card_type="diet_preview",
            card_payload=preview.model_dump(mode="json"),
        )

    # Step 4.5: 明确求助文本 → 帮助说明
    if _is_help_request(stripped):
        return CoachReply(intent="help", text=_HELP_TEXT)

    # Step 4.6: 自由对话（仅对已有生效计划的用户启用；无计划保持兜底 help 以便飞书引导建档）
    active_plan = await get_active_plan(session, user_id)
    if active_plan is not None:
        try:
            llm = (
                chat_llm
                if chat_llm is not None
                else _build_text_llm(is_sandbox=is_sandbox, byok=byok)
            )
        except Exception:
            logger.exception("自由对话初始化模型失败: user_id=%s", user_id)
            return CoachReply(intent="free_chat", text=FREE_CHAT_ERROR_TEXT)

        fc_result = await run_free_chat_turn(
            session,
            user_id=user_id,
            user_text=stripped,
            llm=llm,
            on_partial=on_stream_update,
            throttle_seconds=stream_throttle_seconds,
        )
        return CoachReply(intent="free_chat", text=fc_result.text)

    # Step 4.7: 兜底帮助提示（无生效计划）
    return CoachReply(intent="help", text=_HELP_TEXT)


class CoachOrchestrator:
    """统一教练对话编排门面（封装单窗口路由入口，便于渠道适配器注入）。"""

    async def handle_message(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        text: str = "",
        image_bytes: bytes | None = None,
        is_sandbox: bool = False,
        byok: ByokCredentials | None = None,
    ) -> CoachReply:
        return await handle_coach_message(
            session,
            user_id=user_id,
            text=text,
            image_bytes=image_bytes,
            is_sandbox=is_sandbox,
            byok=byok,
        )
