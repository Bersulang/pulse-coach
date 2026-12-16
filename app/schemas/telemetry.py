import math
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.fitness import ConfidenceLevel, DailyWorkout, MuscleGroup

# =============================================================================
# 1. 受控词表与遥测/演进枚举 (Telemetry, Readiness & Adaptation Taxonomy)
# =============================================================================

BiometricSource = Literal["apple_watch", "mock_panel", "manual_checkin", "nlp_inferred"]
ReadinessZone = Literal["green", "yellow", "red"]
ReadinessLevel = Literal["A", "B", "C"]
OverrideMode = Literal["deload", "active_recovery", "keep"]
WorkoutLogStatus = Literal["completed", "adjusted", "skipped_recovery", "skipped"]
ProactiveEventType = Literal[
    "morning_checkin",
    "inactivity_care",
    "evening_check",
    "weekly_review",
    "monthly_report",
]
ProgressionAction = Literal["progress", "maintain", "deload", "diet_break"]
MemoryCategory = Literal[
    "food_preference",
    "schedule_habit",
    "injury_note",
    "tone_preference",
    "general",
]


# =============================================================================
# 2. 体征遥测与训练打卡契约 (Biometric Telemetry & Workout Check-In DTOs)
# =============================================================================


class BiometricInput(BaseModel):
    """体征与主观恢复上报载荷（内置 iPhone 快捷指令空串/零值宽容清洗）。"""

    source: BiometricSource = "apple_watch"
    local_date: date | None = None
    weight_kg: float | None = Field(default=None, gt=25, lt=300)
    sleep_hours: float | None = Field(default=None, ge=1, le=18)
    rhr: int | None = Field(default=None, ge=30, le=140)
    hrv: float | None = Field(default=None, ge=5, le=250)
    doms: dict[MuscleGroup, int] = Field(default_factory=dict)
    subjective_sleep_score: int | None = Field(default=None, ge=1, le=5)
    subjective_energy: int | None = Field(default=None, ge=1, le=5)
    complaint_text: str = ""

    @field_validator("sleep_hours", "rhr", "hrv", "weight_kg", mode="before")
    @classmethod
    def _sanitize_missing_numeric(cls, value: Any) -> Any:
        """将 iPhone 快捷指令常见的空串、null/none 或 <=0 缺失哨兵值清洗为 None。"""
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped or stripped.lower() in {"null", "none"}:
                return None
            try:
                numeric = float(stripped)
            except ValueError:
                return value
            if not math.isnan(numeric) and numeric <= 0:
                return None
            return stripped
        if isinstance(value, (int, float, Decimal)):
            if not math.isnan(float(value)) and value <= 0:
                return None
        return value

    @field_validator("doms")
    @classmethod
    def _validate_doms_range(cls, value: dict[MuscleGroup, int]) -> dict[MuscleGroup, int]:
        """校验各肌群延迟性肌肉酸痛（DOMS）评分严格落在 1..5。"""
        for muscle, score in value.items():
            if not 1 <= score <= 5:
                raise ValueError(f"{muscle} 的 DOMS 评分必须在 1 到 5 之间")
        return value


class WorkoutSetRecord(BaseModel):
    """单个动作的训练打卡完成明细。"""

    exercise_id: str
    sets_completed: int = Field(ge=0, le=20)
    reps_completed: int | None = Field(default=None, ge=0, le=100)
    weight_kg: float | None = Field(default=None, ge=0, le=500)
    hit_target: bool = True


class WorkoutCheckInRequest(BaseModel):
    """训练打卡上报请求。"""

    day_index: int = Field(ge=1, le=7)
    local_date: date | None = None
    status: WorkoutLogStatus = "completed"
    rpe_score: int | None = Field(default=None, ge=1, le=10)
    sets_detail: list[WorkoutSetRecord] = Field(default_factory=list)
    notes: str = ""


class WorkoutCheckInResponse(BaseModel):
    """训练打卡入库响应（支持同日同计划幂等回放）。"""

    log_id: str
    local_date: date
    day_index: int
    status: WorkoutLogStatus
    rpe_score: int | None = None
    idempotent_replay: bool = False


# =============================================================================
# 3. 准备度评估、日级/周级动态演进与长期记忆契约 (Readiness, Adaptation & Memory)
# =============================================================================


class ReadinessAssessment(BaseModel):
    """当日综合恢复准备度评估结果（融合 14 天动态基线与主观降级）。"""

    score: int = Field(ge=0, le=100)
    zone: ReadinessZone
    level: ReadinessLevel
    baseline_calibrating: bool = False
    wearable_days_used: int = 0
    hrv_baseline: float | None = None
    rhr_baseline: float | None = None
    summary: str
    recommended_action: str


class DailyAdaptResult(BaseModel):
    """日级自适配演进结果（含安全拦截、已练完防篡改、防抖与乐观锁版本推进）。"""

    local_date: date
    safety_blocked: bool = False
    safety_message: str | None = None
    already_completed_today: bool = False
    debounced_no_change: bool = False
    readiness: ReadinessAssessment | None = None
    plan_adjusted: bool = False
    plan_version: int | None = None
    adjustment_summary: str
    adjusted_day: DailyWorkout | None = None


class WeeklyAdaptResult(BaseModel):
    """周级自适应复盘结果（含精记率门控 TDEE 校准与双轨渐进超负荷决策）。"""

    evaluated_date: date
    history_days: int
    valid_weight_days: int
    fine_diet_rate: float = Field(ge=0.0, le=1.0)
    tdee_gate_passed: bool
    tdee_adjusted: bool
    previous_tdee_target: float | None = None
    new_tdee_target: float | None = None
    tdee_reason: str
    progression_action: ProgressionAction
    progression_summary: str
    summary_message: str
    completed_sessions: int = 0
    skipped_sessions: int = 0
    avg_rpe: float | None = None
    weekly_weight_delta_kg: float | None = None


class CoachMemoryItem(BaseModel):
    """教练长期记忆条目视图。"""

    id: str
    category: MemoryCategory
    content: str
    confidence: ConfidenceLevel = "medium"


class WebhookTokenResponse(BaseModel):
    """Webhook 令牌轮换响应（明文仅展示一次）。"""

    webhook_token: str
    note: str


# =============================================================================
# 4. 主动式心跳关怀契约 (Proactive Heartbeat DTOs)
# =============================================================================


class HeartbeatEvent(BaseModel):
    """单用户单次主动式心跳评估事件。"""

    user_id: str
    event_type: ProactiveEventType
    sent: bool
    reason: str
    message: str = ""


class HeartbeatResult(BaseModel):
    """主动式心跳批量扫描执行汇总。"""

    checked_users: int
    notifications_sent: int
    skipped_quiet_hours: int
    skipped_cooldown: int
    events: list[HeartbeatEvent] = Field(default_factory=list)
