import asyncio
import calendar
import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import CoachCard, QuickAction
from app.core.models import BiometricLog, DietLog, EventIdempotencyLog, WorkoutLog
from app.core.repository import (
    _should_enqueue_workbook,
    get_active_plan,
    get_feishu_workbook,
    get_projection_map,
    get_user_profile,
    upsert_projection_map,
)
from app.projections.capabilities import (
    CapabilityUnavailable,
    CardNotifier,
    is_capability_unavailable,
    mark_capability_unavailable,
)
from app.projections.docs_client import DocBlock, DocsClient
from app.projections.outbox import OutboxWorker, enqueue_projection
from app.schemas.fitness import ExerciseItem, WorkoutPlan
from app.tools.catalog import get_exercise_map
from app.tools.progression import compute_ema

logger = logging.getLogger(__name__)

TARGET_DOC_MONTHLY = "feishu_doc_monthly"
TARGET_DOC_MONTHLY_META = "feishu_doc_monthly_meta"
TARGET_DOC_MANUAL = "feishu_doc_manual"
TARGET_DOC_MANUAL_META = "feishu_doc_manual_meta"

_MIN_RECORDED_DAYS_FOR_FULL_REPORT = 7

_MUSCLE_CN: dict[str, str] = {
    "chest": "胸部",
    "back": "背部",
    "shoulders": "肩部",
    "biceps": "肱二头肌",
    "triceps": "肱三头肌",
    "quads": "股四头肌",
    "hamstrings": "腘绳肌",
    "glutes": "臀部",
    "calves": "小腿",
    "core": "核心",
}

_EQUIPMENT_CN: dict[str, str] = {
    "bodyweight": "徒手",
    "dumbbell": "哑铃",
    "barbell": "杠铃",
    "resistance_band": "弹力带",
    "pull_up_bar": "单杠",
    "bench": "训练凳",
    "cable_machine": "龙门架/绳索机",
    "yoga_mat": "瑜伽垫",
    "cardio_machine": "有氧器械",
}

_IMPACT_CN: dict[str, str] = {
    "low": "低冲击",
    "medium": "中等冲击",
    "high": "高冲击",
}

_ACTION_CN: dict[str, str] = {
    "progress": "双渐进超负荷",
    "deload": "减载恢复周",
    "diet_break": "Diet Break（需手动执行）",
    "maintain": "维持当前负荷",
}


def previous_year_month(local_date: date) -> tuple[int, int]:
    """根据当地自然日计算上个月的 (year, month)。"""
    if local_date.month == 1:
        return local_date.year - 1, 12
    return local_date.year, local_date.month - 1


def format_year_month(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def build_docs_unavailable_card() -> CoachCard:
    """飞书云文档权限不可用时的降级说明卡片（仅发送一次）。"""
    return CoachCard(
        title="飞书云文档同步暂未开通",
        theme="orange",
        markdown_body=(
            "当前机器人缺少飞书云文档（docx / drive）相关权限，已自动跳过云文档创建"
            "（月报已降级为卡片内文字摘要，不影响对话与多维表格训练本）。\n\n"
            "如需开启云文档月报与动作手册，请在飞书开发者后台开通云文档权限并发布应用版本，"
            "开通后直接在此窗口发送 **「重新开启文档」** 即可自动恢复。"
        ),
    )


@dataclass(frozen=True)
class WeeklyBucketStat:
    period: str
    planned_days: int
    completed: int
    skipped: int
    recovery: int
    avg_rpe: float | None


@dataclass(frozen=True)
class MonthlyReviewRecord:
    evaluated_date: str
    action: str
    adopted: bool
    summary: str


@dataclass(frozen=True)
class WeightDeltaItem:
    exercise_id: str
    name: str
    start_weight_kg: float
    end_weight_kg: float
    delta_kg: float


@dataclass(frozen=True)
class MonthlyReportData:
    """纯代码计算的月度训练、渐进、身体与饮食统计结果（0 LLM 调用）。"""

    year: int
    month: int
    year_month: str
    days_in_month: int
    recorded_days: int
    is_sparse: bool
    planned_days: int
    completed_sessions: int
    skipped_sessions: int
    recovery_sessions: int
    completion_rate: float | None
    avg_rpe: float | None
    weekly_buckets: tuple[WeeklyBucketStat, ...]
    weekly_reviews: tuple[MonthlyReviewRecord, ...]
    top_weight_changes: tuple[WeightDeltaItem, ...]
    start_weight_ema_kg: float | None
    end_weight_ema_kg: float | None
    weight_delta_kg: float | None
    readiness_green_days: int
    readiness_yellow_days: int
    readiness_red_days: int
    diet_recorded_days: int
    fine_diet_days: int
    fine_diet_rate: float
    avg_daily_calories: float | None
    target_calories: float | None
    next_month_focus: tuple[str, ...]
    workbook_url: str | None


def _build_next_month_focus(
    *,
    goal: str | None,
    planned_days: int,
    completion_rate: float | None,
    avg_rpe: float | None,
    red_days: int,
    fine_diet_rate: float,
    avg_daily_calories: float | None,
    target_calories: float | None,
) -> tuple[str, ...]:
    """基于月度统计的固定规则文案（严禁凭空编造上下文中没有的数字）。"""
    focus: list[str] = []
    if planned_days > 0 and completion_rate is not None and completion_rate < 0.60:
        focus.append("本月训练完成率低于 60%，建议下月适当降低每周训练天数，先把节奏稳定下来。")
    if avg_rpe is not None and avg_rpe >= 8.5:
        focus.append("本月平均体感 RPE 偏高，下月注意控制动作质量并留意睡眠与疲劳恢复。")
    if red_days >= 4:
        focus.append("本月多次触发红灯恢复日，下月优先保障作息规律并合理安排休息日。")
    if fine_diet_rate < 0.50:
        focus.append("本月精细记餐天数偏少，下月可多用拍照或营养表记录主餐，提升热量校准精度。")
    if (
        goal in ("fat_loss", "weight_loss")
        and avg_daily_calories is not None
        and target_calories is not None
        and (avg_daily_calories - target_calories) > 150.0
    ):
        focus.append("本月记录日均摄入高于目标热量，下月可重点关注晚餐与加餐分量。")
    if not focus:
        focus.append("本月整体执行节奏稳定，下月保持当前打卡与记录习惯，按周日复盘稳步推进。")
    return tuple(focus)


async def compute_monthly_report_data(
    session: AsyncSession,
    user_id: str,
    *,
    year: int,
    month: int,
) -> MonthlyReportData:
    """从 PostgreSQL 读取指定自然月全部数据并纯代码汇总为 MonthlyReportData。"""
    days_in_month = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, days_in_month)
    ym = format_year_month(year, month)

    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)
    wb = await get_feishu_workbook(session, user_id)
    workbook_url = wb.url if (wb is not None and wb.url) else None

    workout_rows = list(
        (
            await session.execute(
                select(WorkoutLog)
                .where(
                    WorkoutLog.user_id == user_id,
                    WorkoutLog.local_date >= month_start,
                    WorkoutLog.local_date <= month_end,
                )
                .order_by(WorkoutLog.local_date.asc(), WorkoutLog.recorded_at.asc())
            )
        )
        .scalars()
        .all()
    )
    bio_rows = list(
        (
            await session.execute(
                select(BiometricLog)
                .where(
                    BiometricLog.user_id == user_id,
                    BiometricLog.local_date >= month_start,
                    BiometricLog.local_date <= month_end,
                )
                .order_by(BiometricLog.local_date.asc(), BiometricLog.recorded_at.asc())
            )
        )
        .scalars()
        .all()
    )
    diet_rows = list(
        (
            await session.execute(
                select(DietLog)
                .where(
                    DietLog.user_id == user_id,
                    DietLog.local_date >= month_start,
                    DietLog.local_date <= month_end,
                )
                .order_by(DietLog.local_date.asc(), DietLog.recorded_at.asc())
            )
        )
        .scalars()
        .all()
    )

    recorded_dates = (
        {w.local_date for w in workout_rows}
        | {b.local_date for b in bio_rows}
        | {d.local_date for d in diet_rows}
    )
    recorded_days = len(recorded_dates)
    is_sparse = recorded_days < _MIN_RECORDED_DAYS_FOR_FULL_REPORT

    workout_plan: WorkoutPlan | None = None
    planned_weekdays: set[int] = set()
    plan_ex_names: dict[str, str] = {}
    plan_target_weights: dict[str, float] = {}
    if active_plan is not None and active_plan.workout_plan:
        workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
        planned_weekdays = {d.day_index for d in workout_plan.weekly_schedule}
        for day in workout_plan.weekly_schedule:
            for ex in day.exercises:
                plan_ex_names[ex.exercise_id] = ex.name
                if ex.target_weight_kg is not None:
                    plan_target_weights[ex.exercise_id] = float(ex.target_weight_kg)

    target_calories: float | None = None
    if active_plan is not None:
        if active_plan.tdee_target is not None:
            target_calories = round(float(active_plan.tdee_target), 1)
        elif active_plan.diet_plan and active_plan.diet_plan.get("target_calories") is not None:
            target_calories = round(float(active_plan.diet_plan["target_calories"]), 1)

    # 1. 训练统计与按周完成表
    planned_days = sum(
        1
        for day_num in range(1, days_in_month + 1)
        if date(year, month, day_num).isoweekday() in planned_weekdays
    )
    completed_sessions = sum(1 for w in workout_rows if w.status in ("completed", "adjusted"))
    skipped_sessions = sum(1 for w in workout_rows if w.status == "skipped")
    recovery_sessions = sum(1 for w in workout_rows if w.status == "skipped_recovery")
    completion_rate = round(completed_sessions / planned_days, 3) if planned_days > 0 else None
    valid_rpes = [
        float(w.rpe_score)
        for w in workout_rows
        if w.status not in ("skipped", "skipped_recovery") and w.rpe_score is not None
    ]
    avg_rpe = round(sum(valid_rpes) / len(valid_rpes), 1) if valid_rpes else None

    week_dates_map: dict[tuple[int, int], list[date]] = defaultdict(list)
    for day_num in range(1, days_in_month + 1):
        d_cur = date(year, month, day_num)
        iso_y, iso_w, _ = d_cur.isocalendar()
        week_dates_map[(iso_y, iso_w)].append(d_cur)

    workouts_by_date: dict[date, list[WorkoutLog]] = defaultdict(list)
    for w in workout_rows:
        workouts_by_date[w.local_date].append(w)

    weekly_buckets: list[WeeklyBucketStat] = []
    for wk_key in sorted(week_dates_map):
        wk_days = week_dates_map[wk_key]
        wk_planned = sum(1 for d_cur in wk_days if d_cur.isoweekday() in planned_weekdays)
        wk_logs = [w for d_cur in wk_days for w in workouts_by_date.get(d_cur, [])]
        wk_comp = sum(1 for w in wk_logs if w.status in ("completed", "adjusted"))
        wk_skip = sum(1 for w in wk_logs if w.status == "skipped")
        wk_rec = sum(1 for w in wk_logs if w.status == "skipped_recovery")
        wk_rpes = [
            float(w.rpe_score)
            for w in wk_logs
            if w.status not in ("skipped", "skipped_recovery") and w.rpe_score is not None
        ]
        wk_avg_rpe = round(sum(wk_rpes) / len(wk_rpes), 1) if wk_rpes else None
        weekly_buckets.append(
            WeeklyBucketStat(
                period=f"{wk_days[0].strftime('%m/%d')}-{wk_days[-1].strftime('%m/%d')}",
                planned_days=wk_planned,
                completed=wk_comp,
                skipped=wk_skip,
                recovery=wk_rec,
                avg_rpe=wk_avg_rpe,
            )
        )

    # 2. 渐进统计：本月周复盘结论与是否采纳 + 重量变化最大的 3 个动作
    review_rows = list(
        (
            await session.execute(
                select(EventIdempotencyLog)
                .where(
                    EventIdempotencyLog.idempotency_key.like(
                        f"proactive:{user_id}:{ym}-%:weekly_review"
                    )
                )
                .order_by(EventIdempotencyLog.idempotency_key.asc())
            )
        )
        .scalars()
        .all()
    )
    adopted_rows = list(
        (
            await session.execute(
                select(EventIdempotencyLog).where(
                    EventIdempotencyLog.idempotency_key.like(
                        f"weekly_review_adopted:{user_id}:{ym}-%"
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    adopted_dates: set[str] = set()
    for row in adopted_rows:
        snap = row.response_snapshot if isinstance(row.response_snapshot, dict) else {}
        d_str = str(snap.get("evaluated_date") or "").strip()
        if d_str:
            adopted_dates.add(d_str)

    weekly_reviews: list[MonthlyReviewRecord] = []
    for row in review_rows:
        snap = row.response_snapshot if isinstance(row.response_snapshot, dict) else {}
        payload = snap.get("payload") if isinstance(snap.get("payload"), dict) else snap
        ev_date = str(payload.get("evaluated_date") or "").strip()
        if not ev_date:
            parts = row.idempotency_key.split(":")
            ev_date = parts[2] if len(parts) >= 3 else ym
        action = str(payload.get("progression_action") or "maintain")
        summary = str(payload.get("summary_message") or snap.get("message") or "").strip()
        weekly_reviews.append(
            MonthlyReviewRecord(
                evaluated_date=ev_date,
                action=action,
                adopted=ev_date in adopted_dates,
                summary=summary,
            )
        )

    catalog_map = get_exercise_map()
    weights_by_ex: dict[str, list[float]] = defaultdict(list)
    for w in workout_rows:
        if w.status in ("skipped", "skipped_recovery"):
            continue
        for item in w.sets_detail or []:
            if not isinstance(item, dict):
                continue
            ex_id = str(item.get("exercise_id") or "").strip()
            raw_w = item.get("weight_kg")
            if ex_id and raw_w is not None and not isinstance(raw_w, bool):
                try:
                    w_val = float(raw_w)
                except (TypeError, ValueError):
                    continue
                if w_val > 0:
                    weights_by_ex[ex_id].append(round(w_val, 1))

    weight_deltas: list[WeightDeltaItem] = []
    for ex_id, w_series in weights_by_ex.items():
        if len(w_series) >= 2:
            start_w, end_w = w_series[0], w_series[-1]
        elif len(w_series) == 1 and ex_id in plan_target_weights:
            start_w, end_w = w_series[0], round(plan_target_weights[ex_id], 1)
        else:
            continue
        delta = round(end_w - start_w, 1)
        if abs(delta) < 0.05:
            continue
        ex_name = plan_ex_names.get(ex_id) or (
            catalog_map[ex_id].name if ex_id in catalog_map else ex_id
        )
        weight_deltas.append(
            WeightDeltaItem(
                exercise_id=ex_id,
                name=ex_name,
                start_weight_kg=start_w,
                end_weight_kg=end_w,
                delta_kg=delta,
            )
        )
    weight_deltas.sort(key=lambda item: (-abs(item.delta_kg), item.exercise_id))
    top_weight_changes = tuple(weight_deltas[:3])

    # 3. 身体统计：月初/月末 EMA 体重 + 红黄绿准备度天数分布
    weights_by_date: dict[date, list[float]] = defaultdict(list)
    readiness_by_date: dict[date, int] = {}
    for b in bio_rows:
        if b.weight_kg is not None:
            weights_by_date[b.local_date].append(float(b.weight_kg))
        if b.readiness_score is not None:
            readiness_by_date[b.local_date] = int(b.readiness_score)

    ordered_w_dates = sorted(weights_by_date)
    daily_weights = [sum(weights_by_date[d]) / len(weights_by_date[d]) for d in ordered_w_dates]
    if len(daily_weights) >= 2:
        ema_series = compute_ema(daily_weights)
        start_ema: float | None = round(ema_series[0], 2)
        end_ema: float | None = round(ema_series[-1], 2)
        weight_delta_kg: float | None = round(end_ema - start_ema, 2)
    elif len(daily_weights) == 1:
        start_ema = round(daily_weights[0], 2)
        end_ema = start_ema
        weight_delta_kg = 0.0
    else:
        start_ema = None
        end_ema = None
        weight_delta_kg = None

    green_days = sum(1 for sc in readiness_by_date.values() if sc >= 75)
    yellow_days = sum(1 for sc in readiness_by_date.values() if 50 <= sc < 75)
    red_days = sum(1 for sc in readiness_by_date.values() if sc < 50)

    # 4. 饮食统计：记录天数、精记率、日均热量与目标对比
    cals_by_date: dict[date, float] = defaultdict(float)
    fine_diet_dates: set[date] = set()
    for d_log in diet_rows:
        cals_by_date[d_log.local_date] += float(d_log.calories)
        if d_log.logging_precision == "fine":
            fine_diet_dates.add(d_log.local_date)
    diet_recorded_days = len(cals_by_date)
    fine_diet_days = len(fine_diet_dates)
    fine_diet_rate = round(fine_diet_days / float(days_in_month), 2)
    avg_daily_calories = (
        round(sum(cals_by_date.values()) / diet_recorded_days, 1)
        if diet_recorded_days > 0
        else None
    )

    # 5. 下月关注点（纯规则）
    next_month_focus = _build_next_month_focus(
        goal=profile.goal if profile is not None else None,
        planned_days=planned_days,
        completion_rate=completion_rate,
        avg_rpe=avg_rpe,
        red_days=red_days,
        fine_diet_rate=fine_diet_rate,
        avg_daily_calories=avg_daily_calories,
        target_calories=target_calories,
    )

    return MonthlyReportData(
        year=year,
        month=month,
        year_month=ym,
        days_in_month=days_in_month,
        recorded_days=recorded_days,
        is_sparse=is_sparse,
        planned_days=planned_days,
        completed_sessions=completed_sessions,
        skipped_sessions=skipped_sessions,
        recovery_sessions=recovery_sessions,
        completion_rate=completion_rate,
        avg_rpe=avg_rpe,
        weekly_buckets=tuple(weekly_buckets),
        weekly_reviews=tuple(weekly_reviews),
        top_weight_changes=top_weight_changes,
        start_weight_ema_kg=start_ema,
        end_weight_ema_kg=end_ema,
        weight_delta_kg=weight_delta_kg,
        readiness_green_days=green_days,
        readiness_yellow_days=yellow_days,
        readiness_red_days=red_days,
        diet_recorded_days=diet_recorded_days,
        fine_diet_days=fine_diet_days,
        fine_diet_rate=fine_diet_rate,
        avg_daily_calories=avg_daily_calories,
        target_calories=target_calories,
        next_month_focus=next_month_focus,
        workbook_url=workbook_url,
    )


def build_monthly_report_blocks(data: MonthlyReportData) -> list[DocBlock]:
    """将 MonthlyReportData 渲染为飞书云文档内容块（不含外部图表库）。"""
    blocks: list[DocBlock] = [
        DocBlock(kind="heading1", text=f"{data.year} 年 {data.month} 月训练与营养月报"),
    ]

    if data.is_sparse:
        blocks.append(
            DocBlock(
                kind="text",
                text=(
                    f"本月有记录的天数为 {data.recorded_days} 天（不足 "
                    f"{_MIN_RECORDED_DAYS_FOR_FULL_REPORT} 天），本月记录较少，"
                    "暂不展开完整月度统计。下月保持记录习惯后即可生成完整趋势月报。"
                ),
            )
        )
        blocks.append(DocBlock(kind="divider"))
        if data.workbook_url:
            blocks.append(
                DocBlock(
                    kind="text",
                    text=f"打开多维表格训练本：{data.workbook_url}",
                    link_url=data.workbook_url,
                )
            )
        blocks.append(DocBlock(kind="text", text="趋势图请在训练本的仪表盘中查看。"))
        return blocks

    # 1. 训练
    comp_rate_text = f"{data.completion_rate:.0%}" if data.completion_rate is not None else "暂无"
    rpe_text = f"{data.avg_rpe:.1f}" if data.avg_rpe is not None else "暂无"
    blocks.extend(
        [
            DocBlock(kind="heading2", text="一、训练执行情况"),
            DocBlock(
                kind="bullet",
                text=(
                    f"计划训练日数：{data.planned_days} 天｜"
                    f"完成：{data.completed_sessions} 次｜"
                    f"跳过：{data.skipped_sessions} 次｜"
                    f"红灯恢复：{data.recovery_sessions} 次"
                ),
            ),
            DocBlock(kind="bullet", text=f"月度完成率：{comp_rate_text}｜平均 RPE：{rpe_text}"),
        ]
    )
    table_rows: list[tuple[str, ...]] = [
        ("周期", "计划天数", "完成", "跳过", "红灯恢复", "平均 RPE"),
    ]
    for wk in data.weekly_buckets:
        wk_rpe = f"{wk.avg_rpe:.1f}" if wk.avg_rpe is not None else "-"
        table_rows.append(
            (
                wk.period,
                str(wk.planned_days),
                str(wk.completed),
                str(wk.skipped),
                str(wk.recovery),
                wk_rpe,
            )
        )
    blocks.append(DocBlock(kind="table", rows=tuple(table_rows)))

    # 2. 渐进
    blocks.append(DocBlock(kind="heading2", text="二、渐进与周复盘"))
    if data.weekly_reviews:
        for rev in data.weekly_reviews:
            act_label = _ACTION_CN.get(rev.action, rev.action)
            adopt_label = "已采纳" if rev.adopted else "未采纳"
            blocks.append(
                DocBlock(
                    kind="bullet",
                    text=f"{rev.evaluated_date}：{act_label}（{adopt_label}）— {rev.summary}",
                )
            )
    else:
        blocks.append(DocBlock(kind="bullet", text="本月暂无周复盘推送记录。"))

    if data.top_weight_changes:
        blocks.append(DocBlock(kind="heading3", text="目标/实际重量变化最大的动作（Top 3）"))
        for item in data.top_weight_changes:
            blocks.append(
                DocBlock(
                    kind="bullet",
                    text=(
                        f"{item.name}：{item.start_weight_kg:g} kg → {item.end_weight_kg:g} kg"
                        f"（{item.delta_kg:+g} kg）"
                    ),
                )
            )
    else:
        blocks.append(DocBlock(kind="bullet", text="本月暂无可比较的动作重量变化记录。"))

    # 3. 身体
    blocks.append(DocBlock(kind="heading2", text="三、身体与恢复状态"))
    if data.start_weight_ema_kg is not None and data.end_weight_ema_kg is not None:
        delta_val = data.weight_delta_kg if data.weight_delta_kg is not None else 0.0
        blocks.append(
            DocBlock(
                kind="bullet",
                text=(
                    f"体重（EMA）：月初 {data.start_weight_ema_kg:.2f} kg → "
                    f"月末 {data.end_weight_ema_kg:.2f} kg（变化 {delta_val:+.2f} kg）"
                ),
            )
        )
    else:
        blocks.append(DocBlock(kind="bullet", text="体重（EMA）：本月暂无称重记录。"))
    blocks.append(
        DocBlock(
            kind="bullet",
            text=(
                f"准备度分布：绿灯 {data.readiness_green_days} 天｜"
                f"黄灯 {data.readiness_yellow_days} 天｜"
                f"红灯 {data.readiness_red_days} 天"
            ),
        )
    )

    # 4. 饮食
    blocks.append(DocBlock(kind="heading2", text="四、饮食记录与热量对比"))
    blocks.append(
        DocBlock(
            kind="bullet",
            text=(
                f"记录天数：{data.diet_recorded_days} 天｜"
                f"精记天数：{data.fine_diet_days}/{data.days_in_month} 天"
                f"（精记率 {data.fine_diet_rate:.0%}）"
            ),
        )
    )
    if data.avg_daily_calories is not None and data.target_calories is not None:
        cal_diff = round(data.avg_daily_calories - data.target_calories, 1)
        blocks.append(
            DocBlock(
                kind="bullet",
                text=(
                    f"日均摄入：{data.avg_daily_calories:.0f} kcal｜"
                    f"目标热量：{data.target_calories:.0f} kcal（差值 {cal_diff:+.0f} kcal）"
                ),
            )
        )
    elif data.avg_daily_calories is not None:
        blocks.append(DocBlock(kind="bullet", text=f"日均摄入：{data.avg_daily_calories:.0f} kcal"))
    else:
        blocks.append(DocBlock(kind="bullet", text="本月暂无饮食热量记录。"))

    # 5. 下月关注点
    blocks.append(DocBlock(kind="heading2", text="五、下月关注点"))
    for line in data.next_month_focus:
        blocks.append(DocBlock(kind="bullet", text=line))

    # 6. 末尾：训练本链接与仪表盘提示
    blocks.append(DocBlock(kind="divider"))
    if data.workbook_url:
        blocks.append(
            DocBlock(
                kind="text",
                text=f"打开多维表格训练本：{data.workbook_url}",
                link_url=data.workbook_url,
            )
        )
    blocks.append(DocBlock(kind="text", text="趋势图请在训练本的仪表盘中查看。"))
    return blocks


def format_monthly_report_highlights(data: MonthlyReportData) -> list[str]:
    """提炼月报卡片所需的 3 行要点（严格仅使用 data 中的既有数字）。"""
    if data.is_sparse:
        return [
            f"- 本月共有记录 **{data.recorded_days} 天**（不足 7 天），本月记录较少。",
            f"- 训练完成 **{data.completed_sessions} 次**，跳过 **{data.skipped_sessions} 次**。",
            "- 下月保持日常打卡与称重，月底即可解锁完整月度复盘。",
        ]

    comp_part = f"（完成率 {data.completion_rate:.0%}）" if data.completion_rate is not None else ""
    rpe_part = f"，平均 RPE {data.avg_rpe:.1f}" if data.avg_rpe is not None else ""
    line1 = (
        f"- **训练**：完成 **{data.completed_sessions}/{data.planned_days}** 次{comp_part}"
        f"，跳过 {data.skipped_sessions} 次{rpe_part}。"
    )
    if data.start_weight_ema_kg is not None and data.end_weight_ema_kg is not None:
        delta_v = data.weight_delta_kg if data.weight_delta_kg is not None else 0.0
        line2 = (
            f"- **身体**：EMA 体重 {data.start_weight_ema_kg:.2f} → "
            f"{data.end_weight_ema_kg:.2f} kg（{delta_v:+.2f} kg），"
            f"准备度绿/黄/红 {data.readiness_green_days}/{data.readiness_yellow_days}/"
            f"{data.readiness_red_days} 天。"
        )
    else:
        line2 = (
            f"- **身体**：准备度绿/黄/红 {data.readiness_green_days}/"
            f"{data.readiness_yellow_days}/{data.readiness_red_days} 天（本月暂无称重记录）。"
        )
    if data.avg_daily_calories is not None and data.target_calories is not None:
        line3 = (
            f"- **饮食**：记录 {data.diet_recorded_days} 天（精记率 {data.fine_diet_rate:.0%}），"
            f"日均 **{data.avg_daily_calories:.0f} kcal**（目标 {data.target_calories:.0f} kcal）。"
        )
    else:
        line3 = (
            f"- **饮食**：记录 {data.diet_recorded_days} 天（精记率 {data.fine_diet_rate:.0%}）。"
        )
    return [line1, line2, line3]


def build_monthly_report_card(
    data: MonthlyReportData,
    *,
    doc_url: str | None = None,
) -> CoachCard:
    """构建月报推送卡片：正常带「打开月报」链接按钮；docs 不可用时降级为卡片内文字摘要。"""
    highlights = format_monthly_report_highlights(data)
    if doc_url:
        return CoachCard(
            title=f"{data.year} 年 {data.month} 月训练与营养月报",
            theme="blue",
            markdown_body="\n".join(highlights),
            actions=[
                QuickAction(
                    label="打开月报",
                    action_id="open_monthly_report",
                    style="primary",
                    url=doc_url,
                )
            ],
        )

    # docs 不可用降级为卡片内完整文字摘要
    lines = list(highlights)
    if not data.is_sparse:
        if data.top_weight_changes:
            top_str = "；".join(
                f"{item.name} {item.start_weight_kg:g}→{item.end_weight_kg:g} kg"
                for item in data.top_weight_changes
            )
            lines.append(f"- **重量变化 Top3**：{top_str}")
        lines.append(f"- **下月关注**：{data.next_month_focus[0]}")
    if data.workbook_url:
        lines.append(f"- 训练本：{data.workbook_url}")
    lines.append("趋势图请在训练本的仪表盘中查看。")
    return CoachCard(
        title=f"{data.year} 年 {data.month} 月训练与营养月报（摘要版）",
        theme="blue",
        markdown_body="\n".join(lines),
    )


def extract_plan_exercises(workout_plan: WorkoutPlan) -> list[ExerciseItem]:
    """保序去重提取当前周计划用到的全部动作（同名保留目标重量/最完整安排）。"""
    seen: dict[str, ExerciseItem] = {}
    ordered_ids: list[str] = []
    for day in workout_plan.weekly_schedule:
        for ex in day.exercises:
            if ex.exercise_id not in seen:
                seen[ex.exercise_id] = ex
                ordered_ids.append(ex.exercise_id)
            elif seen[ex.exercise_id].target_weight_kg is None and ex.target_weight_kg is not None:
                seen[ex.exercise_id] = ex
    return [seen[eid] for eid in ordered_ids]


def compute_exercise_set_hash(workout_plan: WorkoutPlan) -> str:
    """对当前计划用到的动作集合（exercise_id 去重排序）计算稳定哈希，判断集合是否变化。"""
    ex_ids = sorted(
        {ex.exercise_id for day in workout_plan.weekly_schedule for ex in day.exercises}
    )
    canonical = ",".join(ex_ids)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def build_exercise_manual_blocks(workout_plan: WorkoutPlan) -> list[DocBlock]:
    """仅为当前计划中用到的动作构建动作手册云文档内容块（每个动作一个二级标题）。"""
    catalog = get_exercise_map()
    plan_exercises = extract_plan_exercises(workout_plan)

    blocks: list[DocBlock] = [
        DocBlock(kind="heading1", text="Pulse-Coach 个人动作手册"),
        DocBlock(
            kind="text",
            text="本手册仅收录你当前生效训练计划中的动作要领与常见错误，方便随时对照参考。",
        ),
        DocBlock(kind="divider"),
    ]

    for ex in plan_exercises:
        rec = catalog.get(ex.exercise_id)
        primary_cn = (
            "、".join(_MUSCLE_CN.get(m, m) for m in (rec.primary_muscles if rec else ()))
            or "、".join(_MUSCLE_CN.get(m, m) for m in ex.target_muscles)
            or "综合肌群"
        )
        secondary_cn = (
            "、".join(_MUSCLE_CN.get(m, m) for m in rec.secondary_muscles)
            if (rec and rec.secondary_muscles)
            else "无"
        )
        equip_cn = (
            "、".join(_EQUIPMENT_CN.get(eq, eq) for eq in rec.required_equipment)
            if rec
            else "按计划器械"
        )
        impact_cn = _IMPACT_CN.get(rec.impact_level, rec.impact_level) if rec else "低冲击"

        if ex.duration_seconds:
            schedule_spec = f"{ex.sets} 组 × {ex.duration_seconds} 秒（组休 {ex.rest_seconds} 秒）"
        else:
            schedule_spec = (
                f"{ex.sets} 组 × {ex.reps_min}-{ex.reps_max} 次（组休 {ex.rest_seconds} 秒）"
            )
        if ex.target_weight_kg is not None:
            schedule_spec += f"，当前目标重量：{ex.target_weight_kg:g} kg"
        if ex.target_note:
            schedule_spec += f"（{ex.target_note.strip()}）"

        blocks.append(DocBlock(kind="heading2", text=ex.name, anchor_key=ex.exercise_id))
        blocks.append(
            DocBlock(
                kind="bullet",
                text=f"主要肌群：{primary_cn}｜次要肌群：{secondary_cn}",
            )
        )
        blocks.append(
            DocBlock(
                kind="bullet",
                text=f"所需器械：{equip_cn}｜冲击等级：{impact_cn}",
            )
        )
        blocks.append(DocBlock(kind="bullet", text=f"当前计划安排：{schedule_spec}"))

        if rec and rec.cues:
            blocks.append(DocBlock(kind="text", text="动作要领："))
            for cue in rec.cues:
                blocks.append(DocBlock(kind="bullet", text=cue))
        if rec and rec.common_mistakes:
            blocks.append(DocBlock(kind="text", text="常见错误："))
            for mistake in rec.common_mistakes:
                blocks.append(DocBlock(kind="bullet", text=mistake))

        blocks.append(DocBlock(kind="text", text="安全提示：如有疼痛请停止并咨询医生。"))
        blocks.append(DocBlock(kind="divider"))

    return blocks


async def get_exercise_manual_links(
    session: AsyncSession,
    user_id: str,
) -> tuple[str | None, dict[str, str]]:
    """读取当前动作手册链接及各动作 block 锚点映射，供训练本「动作说明链接」列使用。"""
    meta_row = await get_projection_map(
        session,
        user_id=user_id,
        entity_type="exercise_manual",
        entity_id="meta",
        target=TARGET_DOC_MANUAL_META,
    )
    if meta_row is None or not meta_row.target_id:
        return None, {}
    try:
        meta = json.loads(meta_row.target_id)
    except json.JSONDecodeError:
        return None, {}
    if not isinstance(meta, dict):
        return None, {}
    url = str(meta.get("url") or "").strip() or None
    raw_anchors = meta.get("anchors")
    anchors = (
        {str(k): str(v) for k, v in raw_anchors.items() if k and v}
        if isinstance(raw_anchors, dict)
        else {}
    )
    return url, anchors


def _decode_json_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


class DocsProjector:
    """飞书云文档投影器：负责月报与个人动作手册的分步幂等写入、重建与能力降级。"""

    def __init__(
        self,
        docs_client: DocsClient,
        *,
        notifier: CardNotifier | None = None,
    ) -> None:
        self._client = docs_client
        self._notifier = notifier
        self._user_locks: dict[str, asyncio.Lock] = {}

    def _lock_for_user(self, user_id: str) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    async def generate_monthly_report_doc(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        year: int,
        month: int,
        report_data: MonthlyReportData | None = None,
    ) -> tuple[MonthlyReportData, str | None]:
        """生成（或断点续传完成）指定自然月的云文档月报；docs 不可用时返回 (data, None)。"""
        async with self._lock_for_user(user_id):
            data = (
                report_data
                if report_data is not None
                else await compute_monthly_report_data(session, user_id, year=year, month=month)
            )
            if await is_capability_unavailable(session, user_id, "docs"):
                return data, None

            ym = data.year_month
            open_id = user_id.removeprefix("feishu_")
            try:
                doc_map = await get_projection_map(
                    session,
                    user_id=user_id,
                    entity_type="monthly_report",
                    entity_id=ym,
                    target=TARGET_DOC_MONTHLY,
                )
                meta_map = await get_projection_map(
                    session,
                    user_id=user_id,
                    entity_type="monthly_report",
                    entity_id=ym,
                    target=TARGET_DOC_MONTHLY_META,
                )
                meta = _decode_json_meta(meta_map.target_id if meta_map else None)

                # Step 1: 建文档后立刻持久化 document_id，重试不重复建文档
                if doc_map is None or not doc_map.target_id:
                    created = await self._client.create_document(
                        f"Pulse-Coach 月报 · {year} 年 {month} 月"
                    )
                    doc_id = created.document_id
                    doc_url = created.url
                    meta = {
                        "doc_id": doc_id,
                        "url": doc_url,
                        "content_written": False,
                        "collaborator_added": False,
                    }
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="monthly_report",
                        entity_id=ym,
                        target=TARGET_DOC_MONTHLY,
                        target_id=doc_id,
                    )
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="monthly_report",
                        entity_id=ym,
                        target=TARGET_DOC_MONTHLY_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()
                else:
                    doc_id = doc_map.target_id
                    doc_url = str(meta.get("url") or f"https://feishu.cn/docx/{doc_id}")

                # Step 2: 写入正文内容块（幂等标记）
                if not meta.get("content_written"):
                    blocks = build_monthly_report_blocks(data)
                    await self._client.append_blocks(doc_id, blocks)
                    meta["content_written"] = True
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="monthly_report",
                        entity_id=ym,
                        target=TARGET_DOC_MONTHLY_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()

                # Step 3: 添加主人可读协作者权限
                if not meta.get("collaborator_added"):
                    if open_id:
                        await self._client.add_collaborator(doc_id, open_id, perm="view")
                    meta["collaborator_added"] = True
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="monthly_report",
                        entity_id=ym,
                        target=TARGET_DOC_MONTHLY_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()

                return data, doc_url
            except CapabilityUnavailable as exc:
                logger.warning(
                    "云文档能力不可用，月报降级为卡片摘要: user_id=%s err=%s", user_id, exc
                )
                await mark_capability_unavailable(
                    session,
                    user_id,
                    "docs",
                    notifier=self._notifier,
                    notice_card=build_docs_unavailable_card(),
                )
                return data, None

    async def sync_exercise_manual(
        self,
        session: AsyncSession,
        user_id: str,
    ) -> str | None:
        """为当前生效计划同步个人「动作手册」：动作集合变更时新建替换映射，旧文档保留不删。"""
        async with self._lock_for_user(user_id):
            if await is_capability_unavailable(session, user_id, "docs"):
                logger.info("云文档能力已标记不可用，跳过动作手册同步: user_id=%s", user_id)
                return None

            active_plan = await get_active_plan(session, user_id)
            if active_plan is None or not active_plan.workout_plan:
                return None

            workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
            if not extract_plan_exercises(workout_plan):
                return None

            current_ex_hash = compute_exercise_set_hash(workout_plan)
            open_id = user_id.removeprefix("feishu_")

            try:
                meta_map = await get_projection_map(
                    session,
                    user_id=user_id,
                    entity_type="exercise_manual",
                    entity_id="meta",
                    target=TARGET_DOC_MANUAL_META,
                )
                meta = _decode_json_meta(meta_map.target_id if meta_map else None)
                same_set = meta.get("ex_hash") == current_ex_hash and bool(meta.get("doc_id"))

                if same_set and meta.get("content_written") and meta.get("collaborator_added"):
                    return str(meta.get("url") or "")

                # Step 1: 无手册或动作集合变化 -> 新建文档并替换映射（旧文档保留不删）
                if not same_set:
                    created = await self._client.create_document("Pulse-Coach 动作手册")
                    doc_id = created.document_id
                    doc_url = created.url
                    meta = {
                        "doc_id": doc_id,
                        "url": doc_url,
                        "ex_hash": current_ex_hash,
                        "anchors": {},
                        "content_written": False,
                        "collaborator_added": False,
                    }
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="exercise_manual",
                        entity_id="current",
                        target=TARGET_DOC_MANUAL,
                        target_id=doc_id,
                    )
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="exercise_manual",
                        entity_id="meta",
                        target=TARGET_DOC_MANUAL_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()
                else:
                    doc_id = str(meta["doc_id"])
                    doc_url = str(meta.get("url") or f"https://feishu.cn/docx/{doc_id}")

                # Step 2: 写入动作块并记录各动作标题块锚点
                if not meta.get("content_written"):
                    blocks = build_exercise_manual_blocks(workout_plan)
                    anchors = await self._client.append_blocks(doc_id, blocks)
                    meta["anchors"] = anchors
                    meta["content_written"] = True
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="exercise_manual",
                        entity_id="meta",
                        target=TARGET_DOC_MANUAL_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()

                # Step 3: 授权主人可读权限
                if not meta.get("collaborator_added"):
                    if open_id:
                        await self._client.add_collaborator(doc_id, open_id, perm="view")
                    meta["collaborator_added"] = True
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="exercise_manual",
                        entity_id="meta",
                        target=TARGET_DOC_MANUAL_META,
                        target_id=json.dumps(meta, ensure_ascii=False),
                    )
                    await session.commit()

                # 手册就绪后触发训练本同步，回填「动作说明链接」列
                if _should_enqueue_workbook(user_id):
                    await enqueue_projection(
                        session,
                        job_type="workbook_sync_plan",
                        entity_ref={
                            "user_id": user_id,
                            "entity_type": "exercise_manual",
                            "entity_id": doc_id,
                        },
                        dedupe_key=f"workbook_sync_plan:{user_id}",
                    )
                    await session.commit()

                return doc_url
            except CapabilityUnavailable as exc:
                logger.warning(
                    "云文档能力不可用，跳过动作手册同步: user_id=%s err=%s", user_id, exc
                )
                await mark_capability_unavailable(
                    session,
                    user_id,
                    "docs",
                    notifier=self._notifier,
                    notice_card=build_docs_unavailable_card(),
                )
                return None

    async def handle_sync_manual_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if user_id:
            await self.sync_exercise_manual(session, user_id)


def register_docs_handlers(worker: OutboxWorker, projector: DocsProjector) -> None:
    """将飞书云文档投影任务（动作手册同步）注册到 OutboxWorker。"""
    worker.register_handler("docs_sync_exercise_manual", projector.handle_sync_manual_job)
