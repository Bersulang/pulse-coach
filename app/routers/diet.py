from datetime import date
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, File, Form, UploadFile
from langchain_core.language_models.chat_models import BaseChatModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.vision_diet import evaluate_daily_budget
from app.common.security import (
    MAX_IMAGE_BYTES,
    ByokCredentials,
    RequestPrincipal,
    parse_byok_headers,
    resolve_principal,
    validate_image_upload,
)
from app.core.database import get_db_session
from app.core.diet_service import confirm_meal_service
from app.core.llm import get_llm
from app.core.repository import (
    get_active_plan,
    get_daily_diet_logs,
    get_user_profile,
    resolve_local_date,
)
from app.schemas.diet import (
    LoggedMealRecord,
    LoggingPrecision,
    MealConfirmRequest,
    MealConfirmResponse,
    MealEstimatePreview,
    MealFoodEstimate,
    RoughMealRequest,
    TodayBudgetResponse,
)
from app.schemas.fitness import MealType
from app.tools.diet_vision import (
    analyze_meal_photo,
    estimate_rough_meal_text,
    estimate_rough_preset,
)

router = APIRouter(prefix="/api/v1/diet", tags=["diet"])


def _build_llm(
    principal: RequestPrincipal,
    byok: ByokCredentials,
    *,
    task_type: Literal["text", "vision"],
) -> BaseChatModel:
    """按请求身份与 BYOK 凭证构建模型实例（匿名沙盒强制切 Mock，绝不消耗真实额度）。"""
    if principal.is_sandbox:
        return get_llm(task_type=task_type, use_mock=True)
    return get_llm(
        task_type=task_type,
        api_key=byok.api_key.get_secret_value() if byok.api_key is not None else None,
        base_url=byok.base_url,
        model=byok.model,
        use_mock=False,
    )


@router.post("/analyze-photo", response_model=MealEstimatePreview)
async def analyze_photo(
    file: Annotated[UploadFile, File()],
    meal_type: Annotated[MealType, Form()],
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
) -> MealEstimatePreview:
    """多模态饮食识图预览：支持成品餐盘与营养成分表，不落库，返回可编辑明细。"""
    raw = await file.read(MAX_IMAGE_BYTES + 1)
    mime_type = validate_image_upload(raw)
    llm = _build_llm(principal, byok, task_type="vision")
    return await analyze_meal_photo(raw, mime_type, meal_type, llm)


@router.post("/rough", response_model=MealEstimatePreview)
async def estimate_rough_meal(
    body: RoughMealRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MealEstimatePreview:
    """粗放记账估算预览：快捷档位 0-Token 秒算，自然语言走文本模型解析，均不落库。"""
    if body.preset is not None:
        active_plan = await get_active_plan(session, principal.user_id)
        target_calories = (
            float(active_plan.tdee_target)
            if (active_plan and active_plan.tdee_target is not None)
            else None
        )
        return estimate_rough_preset(body.meal_type, body.preset, target_calories)

    llm = _build_llm(principal, byok, task_type="text")
    return await estimate_rough_meal_text(body.text or "", body.meal_type, llm)


@router.post("/confirm", response_model=MealConfirmResponse)
async def confirm_meal(
    body: MealConfirmRequest,
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    byok: Annotated[ByokCredentials, Depends(parse_byok_headers)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MealConfirmResponse:
    """确认饮食入账：幂等防重 → 服务端权威重算 → 写库 → 每日预算评估与动态再平衡。"""
    return await confirm_meal_service(
        session,
        user_id=principal.user_id,
        is_sandbox=principal.is_sandbox,
        request=body,
        byok=byok,
    )


@router.get("/today-budget", response_model=TodayBudgetResponse)
async def get_today_budget(
    principal: Annotated[RequestPrincipal, Depends(resolve_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    local_date: date | None = None,
) -> TodayBudgetResponse:
    """查询指定自然日（默认按用户时区当日）的饮食预算汇总与全部已入账餐食明细。"""
    profile = await get_user_profile(session, principal.user_id)
    active_plan = await get_active_plan(session, principal.user_id)

    tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
    resolved_date = resolve_local_date(tz_name, local_date)

    daily_logs = await get_daily_diet_logs(session, principal.user_id, resolved_date)
    budget, _ = evaluate_daily_budget(
        local_date=resolved_date,
        timezone_name=tz_name,
        daily_logs=daily_logs,
        active_plan=active_plan,
    )

    records = [
        LoggedMealRecord(
            log_id=log.id,
            meal_type=cast(MealType, log.meal_type),
            logging_precision=cast(LoggingPrecision, log.logging_precision),
            calories=float(log.calories),
            protein_g=float(log.protein_g),
            carbs_g=float(log.carbs_g),
            fat_g=float(log.fat_g),
            items=[MealFoodEstimate.model_validate(item) for item in log.foods_json],
        )
        for log in daily_logs
    ]
    return TodayBudgetResponse(budget=budget, meals=records)
