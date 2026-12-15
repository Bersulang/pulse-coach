from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.vision_diet import (
    build_vision_diet_rebalance_graph,
    evaluate_daily_budget,
)
from app.common.exceptions import AppException, ErrorCode
from app.common.security import ByokCredentials
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_daily_diet_logs,
    get_idempotent_response,
    get_user_profile,
    insert_diet_log,
    resolve_local_date,
    save_idempotent_response,
)
from app.schemas.diet import MealConfirmRequest, MealConfirmResponse
from app.tools.diet_vision import recompute_confirmed_items

_rebalance_graph = build_vision_diet_rebalance_graph()


def build_rebalance_config(
    *,
    is_sandbox: bool,
    byok: ByokCredentials | None = None,
) -> dict[str, Any]:
    """构建动态再平衡子图 RunnableConfig（沙盒强制 Mock，BYOK 密钥仅内存透传）。"""
    configurable: dict[str, Any] = {
        "use_mock": is_sandbox,
    }
    if not is_sandbox and byok is not None and byok.api_key is not None:
        configurable["byok_api_key"] = byok.api_key.get_secret_value()
        configurable["byok_base_url"] = byok.base_url
        configurable["byok_model"] = byok.model
    return {"configurable": configurable}


async def confirm_meal_service(
    session: AsyncSession,
    *,
    user_id: str,
    is_sandbox: bool,
    request: MealConfirmRequest,
    byok: ByokCredentials | None = None,
) -> MealConfirmResponse:
    """可复用饮食确认入账服务（HTTP 路由与飞书卡片回调共用）。

    完整链路：幂等防重 → 服务端权威重算 → 写库 → 每日预算评估与动态再平衡。
    """
    idempotency_key = f"diet_confirm:{user_id}:{request.client_request_id}"
    cached = await get_idempotent_response(session, idempotency_key)
    if cached is not None:
        return MealConfirmResponse.model_validate(cached).model_copy(
            update={"idempotent_replay": True}
        )

    items, total_kcal, total_pro, total_carbs, total_fat = recompute_confirmed_items(request.items)
    await ensure_user(session, user_id, is_sandbox=is_sandbox)
    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)

    tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
    local_date = resolve_local_date(tz_name, request.local_date)

    try:
        log = await insert_diet_log(
            session,
            user_id=user_id,
            local_date=local_date,
            meal_type=request.meal_type,
            logging_precision=request.logging_precision,
            calories=total_kcal,
            protein_g=total_pro,
            carbs_g=total_carbs,
            fat_g=total_fat,
            items=items,
            client_request_id=request.client_request_id,
        )
    except IntegrityError as exc:
        await session.rollback()
        replayed = await get_idempotent_response(session, idempotency_key)
        if replayed is not None:
            return MealConfirmResponse.model_validate(replayed).model_copy(
                update={"idempotent_replay": True}
            )
        raise AppException(ErrorCode.VALIDATION_ERROR, "重复的饮食确认请求") from exc

    daily_logs = await get_daily_diet_logs(session, user_id, local_date)
    budget, remaining_meals = evaluate_daily_budget(
        local_date=local_date,
        timezone_name=tz_name,
        daily_logs=daily_logs,
        active_plan=active_plan,
        latest_meal_type=request.meal_type,
        latest_meal_calories=total_kcal,
    )

    graph_out = await _rebalance_graph.ainvoke(
        {
            "user_profile": profile,
            "budget": budget,
            "remaining_meal_types": remaining_meals,
        },
        config=build_rebalance_config(is_sandbox=is_sandbox, byok=byok),
    )
    rebalance = graph_out["rebalance"]

    response = MealConfirmResponse(
        log_id=log.id,
        idempotent_replay=False,
        local_date=local_date,
        meal_type=request.meal_type,
        logging_precision=request.logging_precision,
        calories=total_kcal,
        protein_g=total_pro,
        carbs_g=total_carbs,
        fat_g=total_fat,
        budget=budget,
        rebalance=rebalance,
    )
    await save_idempotent_response(
        session,
        idempotency_key=idempotency_key,
        event_type="diet_confirm",
        snapshot=response.model_dump(mode="json"),
    )
    await session.commit()
    return response
