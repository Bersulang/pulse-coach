import re

from pydantic import BaseModel, ConfigDict

from app.schemas.fitness import MedicalRedFlag, UserProfile

# 原文高危症状关键词映射：用于防 Prompt 注入绕过 LLM 抽取，并覆盖跨链路自然语言反馈
_RED_FLAG_PATTERNS: dict[MedicalRedFlag, tuple[re.Pattern[str], ...]] = {
    "chest_pain_or_dizziness": (
        re.compile(r"胸痛|胸口痛|胸口疼|胸疼|胸闷痛|心绞痛|晕厥|昏厥|运动后头晕|眼前发黑"),
        re.compile(r"\b(chest\s+pain|angina|fainting|syncope|dizziness)\b", re.IGNORECASE),
    ),
    "uncontrolled_hypertension": (
        re.compile(r"未控制高血压|高血压未控制|血压飙升|血压极高|严重高血压"),
        re.compile(r"\b(uncontrolled\s+hypertension|hypertensive\s+crisis)\b", re.IGNORECASE),
    ),
    "recent_surgery_or_fracture": (
        re.compile(r"刚做完手术|近期手术|术后康复|急性术后|骨折未愈|刚骨折|韧带断裂"),
        re.compile(r"\b(recent\s+surgery|post[- ]?op|acute\s+fracture)\b", re.IGNORECASE),
    ),
    "pregnancy_high_risk": (
        re.compile(r"高危妊娠|怀孕.*未获医生|孕期.*出血|先兆流产|产后大出血"),
        re.compile(r"\b(high[- ]?risk\s+pregnancy|preeclampsia)\b", re.IGNORECASE),
    ),
    "severe_cardiopulmonary_disease": (
        re.compile(r"严重心脏病|冠心病|心衰|心力衰竭|心肌炎|重度哮喘|严重心肺疾病|心律失常"),
        re.compile(
            r"\b(heart\s+disease|heart\s+failure|myocarditis|arrhythmia|severe\s+asthma)\b",
            re.IGNORECASE,
        ),
    ),
}

# 否定前缀窗口检查（刻意排除“未控制”，避免误放行“未控制高血压”）
_NEGATION_PREFIX = re.compile(
    r"(没有|并无|否认|不存在|非|无|\bno\b|\bnot\b|\bnever\b|\bwithout\b|\bdeny\b)\s*$",
    re.IGNORECASE,
)

_FLAG_LABELS: dict[MedicalRedFlag, str] = {
    "chest_pain_or_dizziness": "运动胸痛/晕厥风险",
    "uncontrolled_hypertension": "未控制高血压",
    "recent_surgery_or_fracture": "急性术后或骨折康复期",
    "pregnancy_high_risk": "高危孕期/产后未获运动许可",
    "severe_cardiopulmonary_disease": "严重心肺疾病",
}


class SafetyTriageResult(BaseModel):
    """跨链路确定性医疗安全分诊结果（只读）。"""

    model_config = ConfigDict(frozen=True)

    blocked: bool
    matched_flags: tuple[MedicalRedFlag, ...] = ()
    reasons: tuple[str, ...] = ()
    message: str | None = None


def scan_raw_text_for_red_flags(raw_text: str) -> tuple[MedicalRedFlag, ...]:
    """确定性扫描原始文本中的高危医疗症状，规避否定语境误报。"""
    if not raw_text or not raw_text.strip():
        return ()

    matched: list[MedicalRedFlag] = []
    for flag, patterns in _RED_FLAG_PATTERNS.items():
        for pattern in patterns:
            for m in pattern.finditer(raw_text):
                prefix = raw_text[max(0, m.start() - 12) : m.start()]
                if not _NEGATION_PREFIX.search(prefix):
                    matched.append(flag)
                    break
            if flag in matched:
                break
    return tuple(matched)


def evaluate_safety_triage(
    profile: UserProfile | None = None,
    raw_text: str = "",
) -> SafetyTriageResult:
    """跨链路公共医疗风险分诊闸门（建档、改档、日级 NLP 反馈共用）。"""
    flag_set: list[MedicalRedFlag] = list(scan_raw_text_for_red_flags(raw_text))
    reasons: list[str] = []

    if profile is not None:
        for flag in profile.medical_red_flags or ():
            if flag not in flag_set:
                flag_set.append(flag)

        if profile.weight_kg is not None and profile.height_cm is not None:
            bmi = profile.weight_kg / ((profile.height_cm / 100.0) ** 2)
            if bmi < 15.0:
                reasons.append(f"BMI 过低（{bmi:.1f} < 15.0），存在严重营养不良风险")
            elif (
                profile.age is not None
                and profile.age < 18
                and profile.goal in ("fat_loss", "weight_loss")
                and bmi < 18.5
            ):
                reasons.append("未成年人且体重偏轻，禁止生成热量缺口减重方案")

    for flag in flag_set:
        reasons.append(f"命中 PAR-Q+ 医疗红线：{_FLAG_LABELS[flag]}")

    if not reasons:
        return SafetyTriageResult(blocked=False)

    reason_text = "；".join(reasons)
    message = (
        f"【安全熔断】系统检测到高危健康风险（{reason_text}），已中止自动生成训练与饮食处方。"
        "Pulse-Coach 仅提供通用健康与运动参考，不构成医疗诊断或治疗建议；"
        "请先咨询执业医师或持证康复治疗师，在获得书面运动许可后再进行训练。"
    )
    return SafetyTriageResult(
        blocked=True,
        matched_flags=tuple(flag_set),
        reasons=tuple(reasons),
        message=message,
    )
