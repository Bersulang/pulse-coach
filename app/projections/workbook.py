import asyncio
import hashlib
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import CoachCard, QuickAction
from app.core.models import BiometricLog, DietLog, FeishuWorkbook
from app.core.repository import (
    delete_projection_maps,
    get_active_plan,
    get_effective_day,
    get_feishu_workbook,
    get_idempotent_response,
    get_projection_map,
    get_user_profile,
    list_daily_session_overrides,
    list_projection_maps,
    mark_safety_blocked_day,
    merge_workout_log,
    resolve_effective_day_from_plan,
    resolve_local_date,
    save_idempotent_response,
    upsert_feishu_workbook,
    upsert_projection_map,
)
from app.projections.bitable_client import (
    BITABLE_FIELD_DATE,
    BITABLE_FIELD_NUMBER,
    BITABLE_FIELD_SINGLE_SELECT,
    BITABLE_FIELD_TEXT,
    MAX_BITABLE_BATCH_SIZE,
    BitableClient,
    BitableFieldSpec,
    BitableRecord,
    BitableViewSpec,
    deterministic_uuid4,
    iter_batches,
)
from app.projections.docs import get_exercise_manual_links
from app.projections.outbox import OutboxWorker
from app.schemas.fitness import ExerciseItem, WorkoutPlan
from app.schemas.telemetry import WorkoutLogStatus, WorkoutSetRecord
from app.tools.safety import evaluate_safety_triage

logger = logging.getLogger(__name__)

WORKBOOK_SCHEMA_VERSION = 1
WORKOUT_WINDOW_DAYS = 14
WORKBOOK_ROW_WARN_THRESHOLD = 1900

WORKOUT_RETENTION_DAYS = 365  # 12 个月
BODY_RETENTION_DAYS = 365  # 12 个月
DIET_RETENTION_DAYS = 180  # 6 个月

TARGET_WORKOUT = "bitable_workout"
TARGET_WORKOUT_READBACK = "bitable_workout_readback"
TARGET_BODY = "bitable_body"
TARGET_DIET = "bitable_diet"

CardNotifier = Callable[[str, CoachCard], Awaitable[str | None]]

_MEAL_TYPE_CN: dict[str, str] = {
    "breakfast": "早餐",
    "lunch": "午餐",
    "dinner": "晚餐",
    "snack": "加餐",
}

_PRECISION_CN: dict[str, str] = {
    "fine": "精算",
    "rough": "粗记",
}

def make_batch_client_token(user_id: str, table_key: str, entity_ids: list[str]) -> str:
    """为单批多维表格创建请求生成确定性 client_token（UUIDv4 格式），确保网络丢包重试幂等。

    注意：飞书要求 client_token 为 UUIDv4 格式，直接使用 uuid5 字符串会被拒绝（错误码 1254037）。
    """
    return deterministic_uuid4(f"workbook|{user_id}|{table_key}|{','.join(entity_ids)}")


@dataclass(frozen=True)
class WorkbookTableSchema:
    """声明式单表规格：表名、字段定义（含 owner 列归属）、附加视图与保留天数。"""

    key: str
    table_name: str
    target: str
    retention_days: int
    fields: tuple[BitableFieldSpec, ...]
    views: tuple[BitableViewSpec, ...] = ()

    @property
    def backend_fields(self) -> frozenset[str]:
        return frozenset(f.name for f in self.fields if f.owner == "backend")

    @property
    def user_fields(self) -> frozenset[str]:
        return frozenset(f.name for f in self.fields if f.owner == "user")


# 声明式训练本 Schema：每个字段的 owner（backend / user）为同步列归属的唯一事实来源。
# 列归属唯一例外（M3b）：用户在卡片上的显式操作（「练完了」/「今天没练」）可通过 Outbox 回写
# 「完成状态」用户列，但仅当目标单元格为空或仍是建行默认值（「待训练」）时写入，绝不覆盖手填值。
WORKBOOK_SCHEMA: dict[str, WorkbookTableSchema] = {
    "workout": WorkbookTableSchema(
        key="workout",
        table_name="训练日志",
        target=TARGET_WORKOUT,
        retention_days=WORKOUT_RETENTION_DAYS,
        fields=(
            BitableFieldSpec("日期", BITABLE_FIELD_DATE, "backend"),
            BitableFieldSpec("动作", BITABLE_FIELD_TEXT, "backend"),
            BitableFieldSpec("目标组数×次数", BITABLE_FIELD_TEXT, "backend"),
            BitableFieldSpec("组间休息（秒）", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("目标重量或RPE", BITABLE_FIELD_TEXT, "backend"),
            BitableFieldSpec("动作说明链接", BITABLE_FIELD_TEXT, "backend"),
            BitableFieldSpec("调整原因", BITABLE_FIELD_TEXT, "backend"),
            BitableFieldSpec("计划版本", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("实际重量", BITABLE_FIELD_NUMBER, "user"),
            BitableFieldSpec("每组实际次数", BITABLE_FIELD_TEXT, "user"),
            BitableFieldSpec("RPE", BITABLE_FIELD_NUMBER, "user"),
            BitableFieldSpec(
                "完成状态",
                BITABLE_FIELD_SINGLE_SELECT,
                "user",
                options=("待训练", "已完成", "部分完成", "跳过", "已跳过", "计划已调整"),
            ),
            BitableFieldSpec("备注", BITABLE_FIELD_TEXT, "user"),
        ),
        views=(
            BitableViewSpec(
                key="workout_today",
                name="今天",
                view_type="grid",
                filter_today_field="日期",
            ),
            BitableViewSpec(
                key="workout_weekly",
                name="按周分组",
                view_type="grid",
                group_by_field="日期",
            ),
        ),
    ),
    "body": WorkbookTableSchema(
        key="body",
        table_name="身体数据",
        target=TARGET_BODY,
        retention_days=BODY_RETENTION_DAYS,
        fields=(
            BitableFieldSpec("日期", BITABLE_FIELD_DATE, "backend"),
            BitableFieldSpec("准备度分数", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec(
                "恢复区间",
                BITABLE_FIELD_SINGLE_SELECT,
                "backend",
                options=("绿灯", "黄灯", "红灯"),
            ),
            BitableFieldSpec("体重(kg)", BITABLE_FIELD_NUMBER, "user"),
            BitableFieldSpec("睡眠时长(h)", BITABLE_FIELD_NUMBER, "user"),
            BitableFieldSpec("精力(1-5)", BITABLE_FIELD_NUMBER, "user"),
        ),
    ),
    "diet": WorkbookTableSchema(
        key="diet",
        table_name="饮食记录",
        target=TARGET_DIET,
        retention_days=DIET_RETENTION_DAYS,
        fields=(
            BitableFieldSpec("日期", BITABLE_FIELD_DATE, "backend"),
            BitableFieldSpec(
                "餐次",
                BITABLE_FIELD_SINGLE_SELECT,
                "backend",
                options=("早餐", "午餐", "晚餐", "加餐"),
            ),
            BitableFieldSpec(
                "记录精度",
                BITABLE_FIELD_SINGLE_SELECT,
                "backend",
                options=("精算", "粗记"),
            ),
            BitableFieldSpec("热量(kcal)", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("蛋白质(g)", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("碳水(g)", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("脂肪(g)", BITABLE_FIELD_NUMBER, "backend"),
            BitableFieldSpec("食物明细", BITABLE_FIELD_TEXT, "backend"),
        ),
    ),
}


def build_workbook_ready_card(url: str) -> CoachCard:
    """构建训练本初始化完成后的「训练本已就绪」通知卡片（带 open_url 跳转按钮）。"""
    return CoachCard(
        title="你的专属「训练本」已就绪",
        theme="green",
        markdown_body=(
            "已为你自动创建多维表格「Pulse-Coach 训练本」，包含**训练日志、身体数据、饮食记录**"
            "三张表，并已为你开通可管理权限。\n\n"
            "未来 14 天的训练课表与饮食/体征记录将自动同步到此表格中；"
            "你只需在表格的个人列填写实际训练重量、次数与备注，后端绝不覆盖你的手写记录。"
        ),
        actions=[
            QuickAction(
                label="打开训练本",
                action_id="open_workbook",
                style="primary",
                url=url,
            )
        ],
    )


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    key = (timezone_name or "").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo("Asia/Shanghai")


def date_to_bitable_ms(d: date, timezone_name: str = "Asia/Shanghai") -> int:
    """按用户本地时区的当地正午 12:00 生成毫秒时间戳，避免 UTC 负时区错位到前一天或跨 DST 零点。"""
    tz = _resolve_tz(timezone_name)
    return int(datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=tz).timestamp() * 1000)


def parse_bitable_date(value: Any, timezone_name: str = "Asia/Shanghai") -> date | None:
    """按用户本地时区容错解析多维表格日期值（支持毫秒时间戳或 ISO YYYY-MM-DD 字符串）。"""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        tz = _resolve_tz(timezone_name)
        return datetime.fromtimestamp(float(value) / 1000.0, tz=tz).date()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _parse_entity_date(entity_id: str) -> date | None:
    """从 entity_id（如 '2026-05-04:1' 或 '2026-05-04'）提取自然日。"""
    prefix = entity_id.split(":", 1)[0].strip()
    try:
        return date.fromisoformat(prefix)
    except ValueError:
        return None


def _filter_fields_by_owner(
    table_key: str,
    fields: dict[str, Any],
    *,
    allowed_owner: str,
) -> dict[str, Any]:
    """严格依据 WORKBOOK_SCHEMA 中声明的 owner 过滤字段，防止误覆盖用户列。"""
    schema = WORKBOOK_SCHEMA[table_key]
    allowed = schema.backend_fields if allowed_owner == "backend" else schema.user_fields
    return {k: v for k, v in fields.items() if k in allowed}


_WEIGHT_SUFFIX_RE = re.compile(r"(?i)\s*(?:kg|公斤)\s*$")
_REPS_SPLIT_RE = re.compile(r"[,，/\s、;；]+")
_RPE_NUMBER_RE = re.compile(r"(?i)^(?:rpe\s*[:：]?\s*)?(\d+(?:\.\d+)?)")

_WORKOUT_STATUS_MAP: dict[str, str] = {
    "已完成": "completed",
    "部分完成": "partial",
    "跳过": "skipped",
    "已跳过": "skipped",
    "待训练": "pending",
    "计划已调整": "adjusted",
}


@dataclass(frozen=True)
class ParsedRow:
    """训练日志单行用户列容错解析结果（严格不含任何后端列）。"""

    weight_kg: float | None = None
    reps_per_set: tuple[int, ...] = ()
    rpe: int | None = None
    status: str | None = None
    raw_status: str = ""
    notes: str = ""

    @property
    def has_performance_data(self) -> bool:
        return bool(
            self.weight_kg is not None
            or self.reps_per_set
            or self.status in ("completed", "partial")
        )

    @property
    def has_user_data(self) -> bool:
        return bool(
            self.has_performance_data
            or self.rpe is not None
            or self.notes
            or self.status == "skipped"
        )


@dataclass(frozen=True)
class ReadbackResult:
    """单日训练本回读执行汇总。"""

    changed: bool = False
    skipped_unchanged: bool = False
    wrote_workout_log: bool = False
    status: WorkoutLogStatus | None = None
    sets_count: int = 0
    rpe_score: int | None = None
    safety_blocked: bool = False


def _extract_bitable_text(value: Any) -> str:
    """容错提取多维表格单元格文本（兼容标量、富文本片段 list 与 {text/value} dict）。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        if math.isnan(float(value)):
            return ""
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        inner = value.get("text") if value.get("text") is not None else value.get("value")
        return _extract_bitable_text(inner)
    if isinstance(value, list):
        parts = [_extract_bitable_text(item) for item in value]
        return "".join(p for p in parts if p).strip()
    return str(value).strip()


def _parse_weight_kg(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if (not math.isnan(val) and 0.0 <= val <= 500.0) else None
    text = _extract_bitable_text(raw)
    if not text:
        return None
    cleaned = _WEIGHT_SUFFIX_RE.sub("", text).strip()
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if math.isnan(val) or not (0.0 <= val <= 500.0):
        return None
    return round(val, 2)


def _parse_reps_per_set(raw: Any) -> tuple[int, ...]:
    if raw is None or isinstance(raw, bool):
        return ()
    if isinstance(raw, (int, float)):
        if math.isnan(float(raw)):
            return ()
        n = int(round(float(raw)))
        return (n,) if 1 <= n <= 100 else ()
    text = _extract_bitable_text(raw)
    if not text:
        return ()
    tokens = [tok.strip() for tok in _REPS_SPLIT_RE.split(text) if tok.strip()]
    reps: list[int] = []
    for tok in tokens:
        cleaned = tok.removesuffix("次").strip()
        if not cleaned:
            continue
        try:
            num = float(cleaned)
        except ValueError:
            continue
        if math.isnan(num):
            continue
        iv = int(round(num))
        if 1 <= iv <= 100:
            reps.append(iv)
        if len(reps) >= 20:
            break
    return tuple(reps)


def _parse_rpe(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        if math.isnan(float(raw)):
            return None
        iv = int(round(float(raw)))
        return iv if 1 <= iv <= 10 else None
    text = _extract_bitable_text(raw)
    if not text:
        return None
    m = _RPE_NUMBER_RE.match(text)
    if m is None:
        return None
    try:
        iv = int(round(float(m.group(1))))
    except ValueError:
        return None
    return iv if 1 <= iv <= 10 else None


def parse_workout_row_user_fields(fields: dict[str, Any]) -> ParsedRow:
    """纯函数：仅读取 WORKBOOK_SCHEMA 中 owner=user 的列并容错解析为 ParsedRow。"""
    user_fields = _filter_fields_by_owner("workout", fields or {}, allowed_owner="user")
    raw_status = _extract_bitable_text(user_fields.get("完成状态"))
    normalized_status = _WORKOUT_STATUS_MAP.get(raw_status)
    return ParsedRow(
        weight_kg=_parse_weight_kg(user_fields.get("实际重量")),
        reps_per_set=_parse_reps_per_set(user_fields.get("每组实际次数")),
        rpe=_parse_rpe(user_fields.get("RPE")),
        status=normalized_status,
        raw_status=raw_status,
        notes=_extract_bitable_text(user_fields.get("备注")),
    )


def _hash_user_fields(fields: dict[str, Any]) -> str:
    """仅对训练日志行中 owner=user 的列计算稳定内容哈希，用于回读增量判重。"""
    user_fields = _filter_fields_by_owner("workout", fields or {}, allowed_owner="user")
    canonical = json.dumps(user_fields, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _parse_row_index(entity_id: str) -> int:
    parts = entity_id.split(":", 1)
    if len(parts) == 2:
        try:
            return int(parts[1])
        except ValueError:
            pass
    return 0


def _has_user_filled_workout_data(fields: dict[str, Any]) -> bool:
    """依据 WORKBOOK_SCHEMA['workout'].user_fields 判断用户是否填写过训练记录。"""
    for field_name in WORKBOOK_SCHEMA["workout"].user_fields:
        val = fields.get(field_name)
        if val is None:
            continue
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                continue
            # 「待训练」为后端建行时的初始状态，不算用户填写
            if field_name == "完成状态" and stripped == "待训练":
                continue
            return True
        return True
    return False


def _format_target_sets_reps(ex: ExerciseItem) -> str:
    if ex.duration_seconds:
        return f"{ex.sets}×{ex.duration_seconds}s"
    return f"{ex.sets}×{ex.reps_min}-{ex.reps_max}"


def _format_target_weight_or_note(ex: ExerciseItem) -> str:
    parts: list[str] = []
    if ex.target_weight_kg is not None:
        parts.append(f"{ex.target_weight_kg:g} kg")
    if ex.target_note:
        parts.append(ex.target_note.strip())
    return "｜".join(p for p in parts if p)


def _readiness_zone_cn(score: int | None) -> str | None:
    if score is None:
        return None
    if score >= 75:
        return "绿灯"
    if score >= 50:
        return "黄灯"
    return "红灯"


class WorkbookProjector:
    """多维表格「训练本」投影器：懒初始化（可重入）、按 app_token 串行写、列归属严格隔离。"""

    def __init__(
        self,
        bitable_client: BitableClient,
        *,
        notifier: CardNotifier | None = None,
        batch_size: int = MAX_BITABLE_BATCH_SIZE,
    ) -> None:
        self._client = bitable_client
        self._notifier = notifier
        self._batch_size = max(1, min(batch_size, MAX_BITABLE_BATCH_SIZE))
        self._app_locks: dict[str, asyncio.Lock] = {}
        self._user_init_locks: dict[str, asyncio.Lock] = {}

    def _lock_for_app(self, app_token: str) -> asyncio.Lock:
        lock = self._app_locks.get(app_token)
        if lock is None:
            lock = asyncio.Lock()
            self._app_locks[app_token] = lock
        return lock

    def _lock_for_user_init(self, user_id: str) -> asyncio.Lock:
        lock = self._user_init_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_init_locks[user_id] = lock
        return lock

    async def ensure_workbook(
        self,
        session: AsyncSession,
        user_id: str,
    ) -> FeishuWorkbook:
        """懒初始化用户专属训练本（分步落库、可重入，中途失败重试不重复创建已完成步骤）。"""
        async with self._lock_for_user_init(user_id):
            wb = await get_feishu_workbook(session, user_id)
            profile = await get_user_profile(session, user_id)
            tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"

            if wb is None:
                app_info = await self._client.create_app("Pulse-Coach 训练本", time_zone=tz_name)
                initial_ids: dict[str, Any] = {}
                if app_info.default_table_id:
                    initial_ids["_default_table_id"] = app_info.default_table_id
                wb = await upsert_feishu_workbook(
                    session,
                    user_id=user_id,
                    app_token=app_info.app_token,
                    url=app_info.url,
                    table_ids=initial_ids,
                    schema_version=WORKBOOK_SCHEMA_VERSION,
                )
                await session.commit()

            async with self._lock_for_app(wb.app_token):
                table_ids: dict[str, Any] = dict(wb.table_ids or {})

                # 1. 按声明式 Schema 建三张表（已建表跳过）
                for key, table_schema in WORKBOOK_SCHEMA.items():
                    if not table_ids.get(key):
                        tid = await self._client.create_table(
                            wb.app_token,
                            table_schema.table_name,
                            list(table_schema.fields),
                        )
                        table_ids[key] = tid
                        wb = await upsert_feishu_workbook(
                            session,
                            user_id=user_id,
                            app_token=wb.app_token,
                            url=wb.url,
                            table_ids=table_ids,
                            schema_version=WORKBOOK_SCHEMA_VERSION,
                        )
                        await session.commit()

                # 2. 创建视图（训练日志的「今天」与「按周分组」视图，已建跳过）
                views_map: dict[str, str] = dict(table_ids.get("_views") or {})
                for key, table_schema in WORKBOOK_SCHEMA.items():
                    tid = str(table_ids[key])
                    for view_spec in table_schema.views:
                        if not views_map.get(view_spec.key):
                            vid = await self._client.create_view(wb.app_token, tid, view_spec)
                            views_map[view_spec.key] = vid
                            table_ids["_views"] = dict(views_map)
                            wb = await upsert_feishu_workbook(
                                session,
                                user_id=user_id,
                                app_token=wb.app_token,
                                url=wb.url,
                                table_ids=table_ids,
                                schema_version=WORKBOOK_SCHEMA_VERSION,
                            )
                            await session.commit()

                # 2.5 清理飞书创建多维表格时自动附带的默认数据表（10 行空白记录）。
                #     只有在三张业务表都已建好、且默认表里没有任何内容时才删除；
                #     若用户已在其中填写过内容则保留，并记录为已处理，避免误删。
                default_tid = str(table_ids.get("_default_table_id") or "")
                if (
                    default_tid
                    and not table_ids.get("_default_table_cleaned")
                    and default_tid not in {str(table_ids.get(k) or "") for k in WORKBOOK_SCHEMA}
                ):
                    default_records = await self._client.list_records(wb.app_token, default_tid)
                    has_content = any(
                        any(v not in (None, "", [], {}) for v in (rec.fields or {}).values())
                        for rec in default_records
                    )
                    if has_content:
                        logger.warning(
                            "训练本默认数据表中已有用户内容，保留不删除: user=%s table=%s",
                            user_id,
                            default_tid,
                        )
                    else:
                        await self._client.delete_table(wb.app_token, default_tid)
                    table_ids["_default_table_cleaned"] = True
                    wb = await upsert_feishu_workbook(
                        session,
                        user_id=user_id,
                        app_token=wb.app_token,
                        url=wb.url,
                        table_ids=table_ids,
                        schema_version=WORKBOOK_SCHEMA_VERSION,
                    )
                    await session.commit()

                # 3. 添加主人为可管理协作者
                if not table_ids.get("_collaborator_added"):
                    open_id = user_id.removeprefix("feishu_")
                    if open_id:
                        await self._client.add_collaborator(
                            wb.app_token,
                            open_id,
                            perm="full_access",
                        )
                    table_ids["_collaborator_added"] = True
                    wb = await upsert_feishu_workbook(
                        session,
                        user_id=user_id,
                        app_token=wb.app_token,
                        url=wb.url,
                        table_ids=table_ids,
                        schema_version=WORKBOOK_SCHEMA_VERSION,
                    )
                    await session.commit()

                # 4. 发送「训练本已就绪」通知卡片（仅拿到 message_id 才标记已发送，失败自动补发）
                if not table_ids.get("_ready_card_sent") and self._notifier is not None:
                    open_id = user_id.removeprefix("feishu_")
                    if open_id:
                        sent_msg_id = await self._notifier(
                            open_id, build_workbook_ready_card(wb.url)
                        )
                        if sent_msg_id:
                            table_ids["_ready_card_sent"] = True
                            wb = await upsert_feishu_workbook(
                                session,
                                user_id=user_id,
                                app_token=wb.app_token,
                                url=wb.url,
                                table_ids=table_ids,
                                schema_version=WORKBOOK_SCHEMA_VERSION,
                            )
                            await session.commit()

            return wb

    async def sync_plan(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        today_override: date | None = None,
    ) -> None:
        """同步生效计划未来 14 天训练日志：严格只写后端列，保留用户手写列与已填变更行。"""
        active_plan = await get_active_plan(session, user_id)
        if active_plan is None or not active_plan.workout_plan:
            return

        wb = await self.ensure_workbook(session, user_id)
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        today = resolve_local_date(tz_name, today_override)

        workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
        table_id = str(wb.table_ids["workout"])
        manual_url, manual_anchors = await get_exercise_manual_links(session, user_id)
        overrides_by_date = await list_daily_session_overrides(
            session,
            user_id,
            start_date=today,
            end_date=today + timedelta(days=WORKOUT_WINDOW_DAYS - 1),
        )
        override_reason_map = {
            "deload": "黄灯降载",
            "active_recovery": "红灯主动恢复",
        }

        # 计算 [today, today + 13] 共 14 天内的期望训练行（按日覆盖优先，未来同星期不串改）
        desired_rows: dict[str, dict[str, Any]] = {}
        for offset in range(WORKOUT_WINDOW_DAYS):
            cur_date = today + timedelta(days=offset)
            override = overrides_by_date.get(cur_date)
            day_plan = resolve_effective_day_from_plan(
                workout_plan,
                cur_date,
                override,
                active_plan_id=active_plan.id,
            )
            if day_plan is None:
                continue
            if override is not None and override.plan_id == active_plan.id:
                if override.source == "weekly_deload":
                    adjust_reason = "周复盘减载周"
                else:
                    adjust_reason = override_reason_map.get(override.mode, "")
            else:
                adjust_reason = ""
            for idx, ex in enumerate(day_plan.exercises, start=1):
                entity_id = f"{cur_date.isoformat()}:{idx}"
                anchor_id = manual_anchors.get(ex.exercise_id)
                if manual_url and anchor_id:
                    manual_link = f"{manual_url}#{anchor_id}"
                else:
                    manual_link = manual_url or ""
                raw_backend = {
                    "日期": date_to_bitable_ms(cur_date, tz_name),
                    "动作": ex.name,
                    "目标组数×次数": _format_target_sets_reps(ex),
                    "组间休息（秒）": ex.rest_seconds,
                    "目标重量或RPE": _format_target_weight_or_note(ex),
                    "动作说明链接": manual_link,
                    "调整原因": adjust_reason,
                    "计划版本": active_plan.plan_version,
                }
                desired_rows[entity_id] = _filter_fields_by_owner(
                    "workout",
                    raw_backend,
                    allowed_owner="backend",
                )

        async with self._lock_for_app(wb.app_token):
            existing_maps = await list_projection_maps(
                session,
                user_id=user_id,
                target=TARGET_WORKOUT,
                entity_type="workout_row",
            )
            map_by_entity = {m.entity_id: m for m in existing_maps}

            to_create_entities: list[str] = []
            to_create_payloads: list[dict[str, Any]] = []
            to_update: list[BitableRecord] = []

            for entity_id, backend_fields in desired_rows.items():
                existing_map = map_by_entity.get(entity_id)
                if existing_map is None:
                    new_row = dict(backend_fields)
                    new_row["完成状态"] = "待训练"
                    to_create_entities.append(entity_id)
                    to_create_payloads.append(new_row)
                else:
                    # 已有行：仅更新 WORKBOOK_SCHEMA 中声明为 backend 的列，绝不触碰用户列
                    to_update.append(
                        BitableRecord(
                            record_id=existing_map.target_id,
                            fields=backend_fields,
                        )
                    )

            # 检测计划变更后被移除的未来行（local_date >= today）
            removed_future_maps = [
                m
                for entity_id, m in map_by_entity.items()
                if entity_id not in desired_rows
                and (_parse_entity_date(entity_id) or date.min) >= today
            ]
            to_delete_ids: list[str] = []
            to_delete_entities: list[str] = []

            if removed_future_maps:
                remote_records = await self._client.list_records(wb.app_token, table_id)
                remote_by_id = {r.record_id: r for r in remote_records}
                for m in removed_future_maps:
                    remote = remote_by_id.get(m.target_id)
                    if remote is None:
                        to_delete_entities.append(m.entity_id)
                        continue
                    if _has_user_filled_workout_data(remote.fields):
                        to_update.append(
                            BitableRecord(
                                record_id=m.target_id,
                                fields={
                                    "完成状态": "计划已调整",
                                    "调整原因": f"计划变更至 v{active_plan.plan_version}",
                                    "计划版本": active_plan.plan_version,
                                },
                            )
                        )
                    else:
                        to_delete_ids.append(m.target_id)
                        to_delete_entities.append(m.entity_id)

            # 每批创建成功后立即写入并提交该批 projection_map，防止后续失败导致重试产生重复行
            if to_create_payloads:
                paired = list(zip(to_create_entities, to_create_payloads, strict=True))
                for batch_pairs in iter_batches(paired, self._batch_size):
                    batch_entities = [eid for eid, _ in batch_pairs]
                    batch_payloads = [payload for _, payload in batch_pairs]
                    client_token = make_batch_client_token(user_id, "workout", batch_entities)
                    created_ids = await self._client.batch_create_records(
                        wb.app_token,
                        table_id,
                        batch_payloads,
                        client_token=client_token,
                    )
                    for entity_id, record_id in zip(batch_entities, created_ids, strict=True):
                        await upsert_projection_map(
                            session,
                            user_id=user_id,
                            entity_type="workout_row",
                            entity_id=entity_id,
                            target=TARGET_WORKOUT,
                            target_id=record_id,
                        )
                    await session.commit()

            if to_update:
                for batch in iter_batches(to_update, self._batch_size):
                    await self._client.batch_update_records(wb.app_token, table_id, batch)

            if to_delete_ids:
                for batch in iter_batches(to_delete_ids, self._batch_size):
                    await self._client.batch_delete_records(wb.app_token, table_id, batch)
            if to_delete_entities:
                await delete_projection_maps(
                    session,
                    user_id=user_id,
                    target=TARGET_WORKOUT,
                    entity_ids=to_delete_entities,
                )
                await session.commit()

    async def upsert_diet(
        self,
        session: AsyncSession,
        user_id: str,
        diet_log_id: str,
    ) -> None:
        """同步单条饮食记录到「饮食记录」表（全部为后端列）。"""
        log = await session.get(DietLog, diet_log_id)
        if log is None or log.user_id != user_id:
            return

        wb = await self.ensure_workbook(session, user_id)
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        table_id = str(wb.table_ids["diet"])

        food_names = "、".join(
            str(item.get("name", "")).strip()
            for item in (log.foods_json or [])
            if isinstance(item, dict) and item.get("name")
        )
        raw_fields = {
            "日期": date_to_bitable_ms(log.local_date, tz_name),
            "餐次": _MEAL_TYPE_CN.get(log.meal_type, log.meal_type),
            "记录精度": _PRECISION_CN.get(log.logging_precision, log.logging_precision),
            "热量(kcal)": float(log.calories),
            "蛋白质(g)": float(log.protein_g),
            "碳水(g)": float(log.carbs_g),
            "脂肪(g)": float(log.fat_g),
            "食物明细": food_names,
        }
        backend_fields = _filter_fields_by_owner("diet", raw_fields, allowed_owner="backend")

        async with self._lock_for_app(wb.app_token):
            existing = await get_projection_map(
                session,
                user_id=user_id,
                entity_type="diet_log",
                entity_id=diet_log_id,
                target=TARGET_DIET,
            )
            if existing is None:
                client_token = make_batch_client_token(user_id, "diet", [diet_log_id])
                created_ids = await self._client.batch_create_records(
                    wb.app_token,
                    table_id,
                    [backend_fields],
                    client_token=client_token,
                )
                if created_ids:
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="diet_log",
                        entity_id=diet_log_id,
                        target=TARGET_DIET,
                        target_id=created_ids[0],
                    )
                    await session.commit()
            else:
                await self._client.batch_update_records(
                    wb.app_token,
                    table_id,
                    [BitableRecord(record_id=existing.target_id, fields=backend_fields)],
                )

    async def upsert_body(
        self,
        session: AsyncSession,
        user_id: str,
        local_date_str: str,
    ) -> None:
        """同步单日身体数据：建行时写入用户列一次，后续更新仅刷新后端列（准备度与区间）。"""
        target_date = date.fromisoformat(local_date_str)
        rows = list(
            (
                await session.execute(
                    select(BiometricLog)
                    .where(
                        BiometricLog.user_id == user_id,
                        BiometricLog.local_date == target_date,
                    )
                    .order_by(BiometricLog.recorded_at.asc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return

        # 合并当日多来源上报中的最新非空指标
        readiness: int | None = None
        weight_kg: float | None = None
        sleep_hours: float | None = None
        for row in rows:
            if row.readiness_score is not None:
                readiness = row.readiness_score
            if row.weight_kg is not None:
                weight_kg = float(row.weight_kg)
            if row.sleep_hours is not None:
                sleep_hours = float(row.sleep_hours)

        wb = await self.ensure_workbook(session, user_id)
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        table_id = str(wb.table_ids["body"])

        raw_backend: dict[str, Any] = {"日期": date_to_bitable_ms(target_date, tz_name)}
        if readiness is not None:
            raw_backend["准备度分数"] = readiness
        zone = _readiness_zone_cn(readiness)
        if zone is not None:
            raw_backend["恢复区间"] = zone
        backend_fields = _filter_fields_by_owner("body", raw_backend, allowed_owner="backend")

        raw_user: dict[str, Any] = {}
        if weight_kg is not None:
            raw_user["体重(kg)"] = weight_kg
        if sleep_hours is not None:
            raw_user["睡眠时长(h)"] = sleep_hours
        initial_user_fields = _filter_fields_by_owner("body", raw_user, allowed_owner="user")

        async with self._lock_for_app(wb.app_token):
            existing = await get_projection_map(
                session,
                user_id=user_id,
                entity_type="body_day",
                entity_id=local_date_str,
                target=TARGET_BODY,
            )
            if existing is None:
                create_fields = {**backend_fields, **initial_user_fields}
                client_token = make_batch_client_token(user_id, "body", [local_date_str])
                created_ids = await self._client.batch_create_records(
                    wb.app_token,
                    table_id,
                    [create_fields],
                    client_token=client_token,
                )
                if created_ids:
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="body_day",
                        entity_id=local_date_str,
                        target=TARGET_BODY,
                        target_id=created_ids[0],
                    )
                    await session.commit()
            else:
                # 已有行：严格只更新后端列，绝不覆盖用户列（体重/睡眠/精力）
                await self._client.batch_update_records(
                    wb.app_token,
                    table_id,
                    [BitableRecord(record_id=existing.target_id, fields=backend_fields)],
                )

    async def prune(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        today_override: date | None = None,
    ) -> dict[str, int]:
        """滚动清理过期飞书行及 projection_map（保留 PG 业务历史）；超 1900 行提前清理。"""
        wb = await get_feishu_workbook(session, user_id)
        if wb is None:
            return {}

        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        today = resolve_local_date(tz_name, today_override)
        deleted_counts: dict[str, int] = {}

        async with self._lock_for_app(wb.app_token):
            for key, table_schema in WORKBOOK_SCHEMA.items():
                table_id = wb.table_ids.get(key)
                if not table_id:
                    continue

                cutoff = today - timedelta(days=table_schema.retention_days)
                remote_records = await self._client.list_records(wb.app_token, str(table_id))
                maps = await list_projection_maps(
                    session,
                    user_id=user_id,
                    target=table_schema.target,
                )
                entity_by_record_id = {m.target_id: m.entity_id for m in maps}

                expired_ids: list[str] = []
                survivors: list[tuple[date, str]] = []
                for rec in remote_records:
                    rec_date = parse_bitable_date(rec.fields.get("日期"), tz_name)
                    if rec_date is None and rec.record_id in entity_by_record_id:
                        rec_date = _parse_entity_date(entity_by_record_id[rec.record_id])

                    if rec_date is not None and rec_date < cutoff:
                        expired_ids.append(rec.record_id)
                    else:
                        survivors.append((rec_date or date.max, rec.record_id))

                extra_trim_ids: list[str] = []
                if len(survivors) > WORKBOOK_ROW_WARN_THRESHOLD:
                    excess = len(survivors) - WORKBOOK_ROW_WARN_THRESHOLD
                    logger.warning(
                        "飞书训练本表行数超过预警阈值(%d): user=%s table=%s current=%d trim=%d",
                        WORKBOOK_ROW_WARN_THRESHOLD,
                        user_id,
                        table_schema.table_name,
                        len(survivors),
                        excess,
                    )
                    survivors.sort(key=lambda pair: (pair[0], pair[1]))
                    extra_trim_ids = [rec_id for _, rec_id in survivors[:excess]]

                all_delete_ids = expired_ids + extra_trim_ids
                if all_delete_ids:
                    for batch in iter_batches(all_delete_ids, MAX_BITABLE_BATCH_SIZE):
                        await self._client.batch_delete_records(
                            wb.app_token,
                            str(table_id),
                            batch,
                        )
                    delete_entities = [
                        entity_by_record_id[rid]
                        for rid in all_delete_ids
                        if rid in entity_by_record_id
                    ]
                    if delete_entities:
                        await delete_projection_maps(
                            session,
                            user_id=user_id,
                            target=table_schema.target,
                            entity_ids=delete_entities,
                        )
                deleted_counts[key] = len(all_delete_ids)

        return deleted_counts

    async def readback_day(
        self,
        session: AsyncSession,
        user_id: str,
        local_date: date,
    ) -> ReadbackResult:
        """从训练本回读指定自然日的用户列，经安全闸门与内容哈希增量判重后合并入 workout_logs。"""
        wb = await get_feishu_workbook(session, user_id)
        if wb is None or not (wb.table_ids or {}).get("workout"):
            return ReadbackResult()

        date_prefix = f"{local_date.isoformat()}:"
        all_workout_maps = await list_projection_maps(
            session,
            user_id=user_id,
            target=TARGET_WORKOUT,
            entity_type="workout_row",
        )
        day_maps = [m for m in all_workout_maps if m.entity_id.startswith(date_prefix)]
        if not day_maps:
            return ReadbackResult()
        day_maps.sort(key=lambda m: _parse_row_index(m.entity_id))

        table_id = str(wb.table_ids["workout"])
        remote_records = await self._client.list_records(wb.app_token, table_id)
        remote_by_id = {r.record_id: r for r in remote_records}

        existing_hash_maps = await list_projection_maps(
            session,
            user_id=user_id,
            target=TARGET_WORKOUT_READBACK,
            entity_type="workout_row_readback",
        )
        hash_by_record_id = {m.entity_id: m.target_id for m in existing_hash_maps}

        row_entries: list[tuple[int, str, dict[str, Any], str]] = []
        changed_records: list[tuple[str, str]] = []
        for m in day_maps:
            remote = remote_by_id.get(m.target_id)
            if remote is None:
                continue
            new_hash = _hash_user_fields(remote.fields)
            row_entries.append(
                (_parse_row_index(m.entity_id), m.target_id, remote.fields, new_hash)
            )
            if hash_by_record_id.get(m.target_id) != new_hash:
                changed_records.append((m.target_id, new_hash))

        if not row_entries:
            return ReadbackResult()
        if not changed_records:
            return ReadbackResult(changed=False, skipped_unchanged=True)

        active_plan = await get_active_plan(session, user_id)
        effective_day = await get_effective_day(
            session,
            user_id,
            local_date,
            active_plan=active_plan,
        )
        exercises = list(effective_day.exercises) if effective_day is not None else []

        parsed_rows: list[tuple[int, str, ParsedRow]] = []
        any_safety_blocked = False
        failed_safety_records: set[str] = set()
        open_id = user_id.removeprefix("feishu_")

        for row_idx, record_id, raw_fields, _new_hash in row_entries:
            parsed = parse_workout_row_user_fields(raw_fields)
            parsed_rows.append((row_idx, record_id, parsed))

            # 自由文本备注必须先过医疗安全闸门；命中时落标并幂等推送红卡（同 record 同内容仅 1 次）
            if parsed.notes:
                triage = evaluate_safety_triage(raw_text=parsed.notes)
                if triage.blocked:
                    any_safety_blocked = True
                    safety_msg = (
                        triage.message or "检测到运动医疗高危风险，请先停止训练并咨询医生。"
                    )
                    await mark_safety_blocked_day(
                        session,
                        user_id=user_id,
                        local_date=local_date,
                        message=safety_msg,
                    )
                    note_hash = hashlib.sha256(parsed.notes.encode("utf-8")).hexdigest()[:16]
                    push_key = f"readback_safety_card:{user_id}:{record_id}:{note_hash}"
                    if (
                        self._notifier is not None
                        and open_id
                        and await get_idempotent_response(session, push_key) is None
                    ):
                        safety_card = CoachCard(
                            title="医疗安全风险提示",
                            theme="red",
                            markdown_body=(
                                f"{safety_msg}\n\n"
                                "今天不再安排训练，身体恢复后明天早上的状态签到会重新评估。"
                            ),
                        )
                        sent_id = await self._notifier(open_id, safety_card)
                        if sent_id:
                            await save_idempotent_response(
                                session,
                                idempotency_key=push_key,
                                event_type="readback_safety_card",
                                snapshot={
                                    "record_id": record_id,
                                    "local_date": local_date.isoformat(),
                                    "message_id": sent_id,
                                },
                            )
                        else:
                            failed_safety_records.add(record_id)

        # 汇总当日多行用户列 -> WorkoutSetRecord 与当日状态 / RPE
        set_records: list[WorkoutSetRecord] = []
        rpe_candidates: list[int] = []
        any_completed_or_partial = False
        all_skipped = True

        for row_idx, _record_id, parsed in parsed_rows:
            if parsed.rpe is not None:
                rpe_candidates.append(parsed.rpe)
            if parsed.status != "skipped":
                all_skipped = False
            if parsed.has_performance_data:
                any_completed_or_partial = True
                ex = exercises[row_idx - 1] if 1 <= row_idx <= len(exercises) else None
                ex_id = ex.exercise_id if ex is not None else f"row_{row_idx}"
                if parsed.reps_per_set:
                    sets_completed = len(parsed.reps_per_set)
                    reps_completed: int | None = min(parsed.reps_per_set)
                    if ex is not None and ex.reps_min is not None:
                        hit_target = all(r >= ex.reps_min for r in parsed.reps_per_set)
                    else:
                        hit_target = parsed.status != "partial"
                else:
                    sets_completed = (
                        ex.sets if (ex is not None and parsed.status == "completed") else 0
                    )
                    reps_completed = None
                    hit_target = parsed.status == "completed"
                set_records.append(
                    WorkoutSetRecord(
                        exercise_id=ex_id,
                        sets_completed=sets_completed,
                        reps_completed=reps_completed,
                        weight_kg=parsed.weight_kg,
                        hit_target=hit_target,
                    )
                )

        derived_status: WorkoutLogStatus | None = None
        if any_completed_or_partial:
            derived_status = "completed"
        elif parsed_rows and all_skipped:
            derived_status = "skipped"

        derived_rpe = max(rpe_candidates) if rpe_candidates else None
        wrote_log = False
        final_rpe = derived_rpe
        if derived_status is not None:
            merged = await merge_workout_log(
                session,
                user_id=user_id,
                plan_id=active_plan.id if active_plan is not None else None,
                day_index=local_date.isoweekday(),
                local_date=local_date,
                status=derived_status,
                rpe_score=derived_rpe,
                sets_detail=[item.model_dump(mode="json") for item in set_records],
                source="workbook",
            )
            wrote_log = True
            final_rpe = merged.rpe_score

        for record_id, new_hash in changed_records:
            if record_id in failed_safety_records:
                continue
            await upsert_projection_map(
                session,
                user_id=user_id,
                entity_type="workout_row_readback",
                entity_id=record_id,
                target=TARGET_WORKOUT_READBACK,
                target_id=new_hash,
            )

        return ReadbackResult(
            changed=True,
            skipped_unchanged=False,
            wrote_workout_log=wrote_log,
            status=derived_status,
            sets_count=len(set_records),
            rpe_score=final_rpe,
            safety_blocked=any_safety_blocked,
        )

    async def writeback_card_status(
        self,
        session: AsyncSession,
        user_id: str,
        local_date: date,
        target_status: str,
    ) -> int:
        """列归属唯一例外：卡片显式操作仅在单元格为空或「待训练」时回写「完成状态」，绝不覆盖手填值。"""
        wb = await get_feishu_workbook(session, user_id)
        if wb is None or not (wb.table_ids or {}).get("workout"):
            return 0

        date_prefix = f"{local_date.isoformat()}:"
        all_workout_maps = await list_projection_maps(
            session,
            user_id=user_id,
            target=TARGET_WORKOUT,
            entity_type="workout_row",
        )
        day_maps = [m for m in all_workout_maps if m.entity_id.startswith(date_prefix)]
        if not day_maps:
            return 0

        table_id = str(wb.table_ids["workout"])
        async with self._lock_for_app(wb.app_token):
            remote_records = await self._client.list_records(wb.app_token, table_id)
            remote_by_id = {r.record_id: r for r in remote_records}

            to_update: list[BitableRecord] = []
            for m in day_maps:
                remote = remote_by_id.get(m.target_id)
                if remote is None:
                    continue
                cur_status = _extract_bitable_text(remote.fields.get("完成状态")).strip()
                if cur_status in ("", "待训练"):
                    to_update.append(
                        BitableRecord(
                            record_id=m.target_id,
                            fields={"完成状态": target_status},
                        )
                    )

            if to_update:
                for batch in iter_batches(to_update, self._batch_size):
                    await self._client.batch_update_records(wb.app_token, table_id, batch)
            return len(to_update)

    async def handle_sync_plan_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if user_id:
            await self.sync_plan(session, user_id)

    async def handle_upsert_diet_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        diet_log_id = str(payload.get("entity_id") or "").strip()
        if user_id and diet_log_id:
            await self.upsert_diet(session, user_id, diet_log_id)

    async def handle_upsert_body_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        local_date_str = str(payload.get("entity_id") or "").strip()
        if user_id and local_date_str:
            await self.upsert_body(session, user_id, local_date_str)

    async def handle_prune_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if user_id:
            await self.prune(session, user_id)

    async def handle_readback_day_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        raw_date = str(payload.get("local_date") or "").strip()
        if not user_id or not raw_date:
            return
        try:
            target_date = date.fromisoformat(raw_date)
        except ValueError:
            return
        await self.readback_day(session, user_id, target_date)

    async def handle_writeback_status_job(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
    ) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        raw_date = str(payload.get("local_date") or "").strip()
        target_status = str(payload.get("target_status") or "").strip()
        if not user_id or not raw_date or not target_status:
            return
        try:
            target_date = date.fromisoformat(raw_date)
        except ValueError:
            return
        await self.writeback_card_status(session, user_id, target_date, target_status)


def register_workbook_handlers(worker: OutboxWorker, projector: WorkbookProjector) -> None:
    """将多维表格「训练本」投影与回读/回写任务处理器注册到 OutboxWorker。"""
    worker.register_handler("workbook_sync_plan", projector.handle_sync_plan_job)
    worker.register_handler("workbook_upsert_diet", projector.handle_upsert_diet_job)
    worker.register_handler("workbook_upsert_body", projector.handle_upsert_body_job)
    worker.register_handler("workbook_prune", projector.handle_prune_job)
    worker.register_handler("workbook_readback_day", projector.handle_readback_day_job)
    worker.register_handler("workbook_writeback_status", projector.handle_writeback_status_job)
