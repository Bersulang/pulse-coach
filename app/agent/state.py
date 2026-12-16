from typing import Annotated, Any

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field

from app.schemas.fitness import (
    ConfidenceLevel,
    DietPlan,
    DietPlanDraft,
    EvidenceItem,
    ExerciseCandidate,
    FoodCandidate,
    GoalPolicy,
    MacroTargets,
    UserProfile,
    ValidationIssue,
    WorkoutPlan,
    WorkoutPlanDraft,
)


class PlanGenerationState(BaseModel):
    """链路一主规划图的全局状态。

    写入纪律：
    - 并行专家节点（WorkoutPlannerNode / DietitianNode）严格只写各自 Draft 字段；
    - validation_errors 与 retry_count 刻意不加 reducer，仅允许 Fan-in 后的
      HeadCoachValidatorNode 全量覆写；并行分支误写将触发 LangGraph InvalidUpdateError。
    """

    # 入口标识与多轮对话历史
    user_id: str
    messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)
    revision_feedback: str | None = None

    # 阶段 1：建档画像与跨链路安全熔断状态
    user_profile: UserProfile | None = None
    coach_memories: list[dict[str, Any]] = Field(default_factory=list)
    missing_tier1_fields: list[str] = Field(default_factory=list)
    safety_blocked: bool = False
    safety_message: str | None = None

    # 阶段 2：确定性策略、代谢目标与三锚定白名单
    goal_policy: GoalPolicy | None = None
    policy_warnings: list[str] = Field(default_factory=list)
    bmr: float | None = None
    tdee_target: float | None = None
    macro_targets: MacroTargets | None = None
    data_confidence: ConfidenceLevel | None = None
    available_exercises: list[ExerciseCandidate] = Field(default_factory=list)
    available_foods: list[FoodCandidate] = Field(default_factory=list)
    evidence_context: list[EvidenceItem] = Field(default_factory=list)

    # 阶段 3：并行专家草案（Draft DTO）与主教练仲裁控制
    workout_draft: WorkoutPlanDraft | None = None
    diet_draft: DietPlanDraft | None = None
    validation_errors: list[ValidationIssue] = Field(default_factory=list)
    retry_count: int = 0
    is_fallback: bool = False

    # 阶段 4：确定性回填与精算后的成品（Domain DTO）
    workout_plan: WorkoutPlan | None = None
    diet_plan: DietPlan | None = None
