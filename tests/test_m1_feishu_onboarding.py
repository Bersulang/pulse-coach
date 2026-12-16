import asyncio
import json
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.agent.graphs import build_plan_generation_graph
from app.channels.base import CoachCard
from app.channels.feishu import (
    FEISHU_IMAGE_ACK_EMOJI,
    FeishuChannelAdapter,
    _build_feishu_event_handler,
    render_feishu_card,
)
from app.channels.feishu_onboarding import parse_onboarding_form
from app.core.database import AsyncSessionLocal
from app.core.mock_llm import FakeStructuredChatModel
from app.core.models import ActivePlan, EventIdempotencyLog, ThreadRun, User, UserProfileModel
from app.core.repository import ensure_user, upsert_user_profile
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.metabolism import build_goal_policy

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _M1FakeFeishuAdapter(FeishuChannelAdapter):
    """M1 零网络依赖测试替身：支持记录卡片发送/更新、表情回复与后台规划图注入。"""

    def __init__(
        self,
        *,
        owner_open_id: str = "",
        is_sandbox: bool = True,
        plan_graph: Any | None = None,
        fail_reaction: bool = False,
    ) -> None:
        self.app_id = "cli_m1_fake"
        self._app_secret = "secret_m1_fake"
        self.owner_open_id = owner_open_id
        self.is_sandbox = is_sandbox
        self._plan_graph = plan_graph or build_plan_generation_graph()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._fail_reaction = fail_reaction
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.updated_cards: list[tuple[str, CoachCard]] = []
        self.reactions: list[tuple[str, str]] = []
        self._seq = 0

    async def send_text(self, target_id: str, text: str) -> str | None:
        self._seq += 1
        return f"om_m1_txt_{self._seq}_{uuid4().hex[:6]}"

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        self._seq += 1
        msg_id = f"om_m1_card_{self._seq}_{uuid4().hex[:6]}"
        self.sent_cards.append((target_id, msg_id, card))
        return msg_id

    async def update_card(self, message_id: str, card: CoachCard) -> bool:
        self.updated_cards.append((message_id, card))
        return True

    async def add_message_reaction(
        self,
        message_id: str,
        emoji_type: str = FEISHU_IMAGE_ACK_EMOJI,
    ) -> bool:
        self.reactions.append((message_id, emoji_type))
        if self._fail_reaction:
            raise RuntimeError("模拟飞书表情回复接口超时")
        return True

    async def download_image_resource(self, message_id: str, image_key: str) -> bytes | None:
        return _TINY_PNG


def _valid_onboarding_form() -> dict[str, Any]:
    return {
        "gender": "male",
        "age": "28",
        "height_cm": "176",
        "weight_kg": "75.5",
        "goal": "fat_loss",
        "days_per_week": "3",
        "equipment": ["dumbbell", "yoga_mat"],
        "injuries": ["none"],
        "timezone": "Asia/Shanghai",
    }


async def _cleanup_m1_user(
    open_id: str,
    *,
    extra_keys: list[str] | None = None,
) -> None:
    user_id = f"feishu_{open_id}"
    async with AsyncSessionLocal() as session:
        keys = [f"feishu_onboarding_draft:{open_id}"]
        if extra_keys:
            keys.extend(extra_keys)
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.in_(keys)
                | EventIdempotencyLog.idempotency_key.like(f"diet_confirm:{user_id}:%")
            )
        )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


# =============================================================================
# 1. parse_onboarding_form 多形态输入纯单测
# =============================================================================


def test_parse_onboarding_form_multi_shape_and_validation() -> None:
    # 形态 1：字符串数字、单元素 list 单选、逗号分隔多选字符串、无伤病映射为 []
    patch, errors = parse_onboarding_form(
        {
            "gender": ["male"],
            "age": " 30 ",
            "height_cm": "178.5",
            "weight_kg": 74,
            "goal": {"value": "hypertrophy"},
            "days_per_week": "4",
            "equipment": "dumbbell, bench，yoga_mat",
            "injuries": "none",
            "timezone": "",
        }
    )
    assert errors == []
    assert patch.gender == "male"
    assert patch.age == 30
    assert patch.height_cm == 178.5
    assert patch.weight_kg == 74.0
    assert patch.goal == "hypertrophy"
    assert patch.days_per_week == 4
    assert patch.equipment == ["dumbbell", "bench", "yoga_mat"]
    assert patch.injuries == []
    assert patch.timezone == "Asia/Shanghai"

    # 形态 2：JSON 数组字符串多选 + 混选 none 与真实伤病
    patch2, errors2 = parse_onboarding_form(
        {
            "gender": "女",
            "age": 26,
            "height_cm": 165,
            "weight_kg": 56.2,
            "goal": "fat_loss",
            "days_per_week": 3,
            "equipment": '["bodyweight", "resistance_band"]',
            "injuries": ["none", "knee_pain"],
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors2 == []
    assert patch2.gender == "female"
    assert patch2.equipment == ["bodyweight", "resistance_band"]
    assert patch2.injuries == ["knee_pain"]
    assert patch2.timezone == "Asia/Tokyo"

    # 形态 3：非法输入应返回明确错误列表并保留合法字段
    bad_patch, bad_errors = parse_onboarding_form(
        {
            "gender": "male",
            "age": "abc",
            "height_cm": "500",
            "weight_kg": "10",
            "goal": "unknown_goal",
            "days_per_week": "9",
            "equipment": [],
            "injuries": ["invalid_injury"],
            "timezone": "Mars/Phobos",
        }
    )
    assert bad_patch.gender == "male"
    assert len(bad_errors) >= 7


# =============================================================================
# 2. 端到端建档 -> PAR-Q -> 进度卡 -> 预览卡 -> 确认生效 + 重复确认幂等
# =============================================================================


async def test_m1_end_to_end_onboarding_to_active_plan_and_idempotent_approve() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_e2e_{suffix}"
    user_id = f"feishu_{open_id}"
    msg_1 = f"om_m1_hello_{suffix}"
    adapter = _M1FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
    extra_keys: list[str] = [f"feishu_msg:{msg_1}"]

    try:
        # 1. 首条文字消息（无生效计划）-> 引导建档表单卡片
        await adapter.handle_feishu_message_async(open_id=open_id, message_id=msg_1, text="你好")
        assert len(adapter.sent_cards) == 1
        form_msg_id = adapter.sent_cards[0][1]
        form_card = adapter.updated_cards[-1][1]
        rendered_form = render_feishu_card(form_card)
        assert rendered_form["schema"] == "2.0"
        assert rendered_form["config"] == {"update_multi": True}
        assert any(el.get("tag") == "form" for el in rendered_form["body"]["elements"])

        # 2. 提交建档表单 -> Patch 确认 + 发送 PAR-Q 安全筛查卡片
        parq_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        assert parq_card is not None
        assert "PAR-Q+" in parq_card.title
        parq_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_card_action:{form_msg_id}")

        # 3. 提交 PAR-Q（无高危项）-> 发出进度卡片并在后台跑完 PlanGenerationGraph -> 替换为预览卡
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=parq_msg_id,
            action_id="onboarding_submit_parq",
            value={"action_id": "onboarding_submit_parq"},
            form_value={"medical_red_flags": []},
        )
        extra_keys.append(f"feishu_card_action:{parq_msg_id}")
        progress_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_plan_preview:{progress_msg_id}")
        extra_keys.append(f"feishu_card_action:{progress_msg_id}")

        await adapter.wait_for_background_tasks()

        # 校验预览卡片内容与按钮（按钮不含 thread_id）
        preview_card = adapter.updated_cards[-1][1]
        assert "方案预览" in preview_card.title
        assert "每日营养目标" in preview_card.markdown_body
        assert [a.action_id for a in preview_card.actions] == ["plan_approve", "plan_revise"]
        for action in preview_card.actions:
            assert "thread_id" not in action.payload

        # 4. 点击「确认生效」-> 写入 PG active_plans，thread_run 版本递增
        approved_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=progress_msg_id,
            action_id="plan_approve",
            value={"action_id": "plan_approve"},
        )
        assert approved_card is not None
        assert approved_card.theme == "green"
        assert "方案已生效" in approved_card.title
        assert approved_card.actions == []

        async with AsyncSessionLocal() as session:
            plans = list(
                (
                    await session.execute(
                        select(ActivePlan).where(
                            ActivePlan.user_id == user_id,
                            ActivePlan.status == "active",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(plans) == 1
            assert plans[0].plan_version == 1
            expected_tid = f"thr_feishu_{open_id}_1"
            assert plans[0].thread_id == expected_tid

            run_row = await session.get(ThreadRun, expected_tid)
            assert run_row is not None
            assert run_row.plan_version == 1
            assert run_row.status == "completed"

        # 5. 重复点击「确认生效」必须幂等
        updates_before = len(adapter.updated_cards)
        dup = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=progress_msg_id,
            action_id="plan_approve",
            value={"action_id": "plan_approve"},
        )
        assert dup is None
        assert len(adapter.updated_cards) == updates_before
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 3. PAR-Q 勾选高危项 -> 红色转诊卡片，图未被调用，无生效计划
# =============================================================================


async def test_m1_parq_red_flag_blocks_without_invoking_graph() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_parq_{suffix}"
    user_id = f"feishu_{open_id}"
    form_msg_id = f"om_parq_form_{suffix}"
    extra_keys = [f"feishu_card_action:{form_msg_id}"]

    class _NeverCallGraph:
        called = False

        async def astream(self, *args: Any, **kwargs: Any):
            self.called = True
            raise AssertionError("PAR-Q 高危熔断时严禁调用 PlanGenerationGraph")
            yield  # pragma: no cover

    spy_graph = _NeverCallGraph()
    adapter = _M1FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True, plan_graph=spy_graph)

    try:
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        parq_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_card_action:{parq_msg_id}")

        red_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=parq_msg_id,
            action_id="onboarding_submit_parq",
            value={"action_id": "onboarding_submit_parq"},
            form_value={"medical_red_flags": ["chest_pain_or_dizziness"]},
        )
        await adapter.wait_for_background_tasks()

        assert red_card is not None
        assert red_card.theme == "red"
        assert spy_graph.called is False

        async with AsyncSessionLocal() as session:
            prof_row = await session.get(UserProfileModel, user_id)
            assert prof_row is not None
            assert prof_row.profile_json["medical_red_flags"] == ["chest_pain_or_dizziness"]

            active = (
                await session.execute(select(ActivePlan).where(ActivePlan.user_id == user_id))
            ).scalar_one_or_none()
            assert active is None

            draft = await session.get(EventIdempotencyLog, f"feishu_onboarding_draft:{open_id}")
            assert draft is not None
            assert draft.response_snapshot["stage"] == "safety_blocked"
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 4. 表单非法值 -> 回显错误并允许重新提交
# =============================================================================


async def test_m1_onboarding_form_validation_error_echoes_and_allows_resubmit() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_err_{suffix}"
    form_msg_id = f"om_err_form_{suffix}"
    adapter = _M1FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
    extra_keys = [f"feishu_card_action:{form_msg_id}"]

    try:
        bad_form = _valid_onboarding_form()
        bad_form["age"] = "999"
        bad_form["equipment"] = []

        err_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=bad_form,
        )
        assert err_card is not None
        assert err_card.theme == "orange"
        assert "年龄" in err_card.markdown_body
        assert "器材" in err_card.markdown_body
        # 验证回显：先前合法身高 176 保留在表单 default_value 中
        rendered = render_feishu_card(err_card)
        form_el = next(el for el in rendered["body"]["elements"] if el.get("tag") == "form")
        height_el = next(el for el in form_el["elements"] if el.get("name") == "height_cm")
        assert height_el["default_value"] == "176"

        # 修正后重新提交同一张卡片 -> 成功并发送 PAR-Q 卡片
        parq_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        assert parq_card is not None
        assert "PAR-Q+" in parq_card.title
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 5. 我要调整 -> revision_feedback 注入双专家输入；第 4 轮调整被拒绝
# =============================================================================


async def test_m1_plan_revision_injects_feedback_and_enforces_3_round_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_rev_{suffix}"
    form_msg_id = f"om_rev_form_{suffix}"
    adapter = _M1FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
    extra_keys: list[str] = [f"feishu_card_action:{form_msg_id}"]
    captured_payloads: list[tuple[str, dict[str, Any]]] = []

    class _SpyMockModel(FakeStructuredChatModel):
        def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
            base_runnable = super().with_structured_output(schema, **kwargs)

            def _wrapped(messages: Any) -> Any:
                raw = messages[-1].content
                if isinstance(raw, str) and raw.startswith("{"):
                    captured_payloads.append((schema.__name__, json.loads(raw)))
                return base_runnable.invoke(messages)

            from langchain_core.runnables import RunnableLambda

            return RunnableLambda(_wrapped)

    monkeypatch.setattr(
        "app.agent.nodes.planners.get_node_llm",
        lambda *a, **kw: _SpyMockModel(simulate_retry=False),
    )

    try:
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        parq_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_card_action:{parq_msg_id}")

        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=parq_msg_id,
            action_id="onboarding_submit_parq",
            value={"action_id": "onboarding_submit_parq"},
            form_value={"medical_red_flags": []},
        )
        current_preview_id = adapter.sent_cards[-1][1]
        extra_keys.extend(
            [
                f"feishu_plan_preview:{current_preview_id}",
                f"feishu_card_action:{current_preview_id}",
            ]
        )
        await adapter.wait_for_background_tasks()

        # 执行 3 轮调整
        for round_idx in range(1, 4):
            feedback = f"第{round_idx}轮偏好：增加上肢训练且减少鸡胸肉"
            captured_payloads.clear()

            revise_card = await adapter.handle_card_action_async(
                open_id=open_id,
                open_message_id=current_preview_id,
                action_id="plan_revise",
                value={"action_id": "plan_revise"},
            )
            assert revise_card is not None
            assert "调整" in revise_card.markdown_body

            rev_msg_id = f"om_rev_msg_{round_idx}_{suffix}"
            extra_keys.append(f"feishu_msg:{rev_msg_id}")
            await adapter.handle_feishu_message_async(
                open_id=open_id,
                message_id=rev_msg_id,
                text=feedback,
            )
            current_preview_id = adapter.sent_cards[-1][1]
            extra_keys.extend(
                [
                    f"feishu_plan_preview:{current_preview_id}",
                    f"feishu_card_action:{current_preview_id}",
                ]
            )
            await adapter.wait_for_background_tasks()

            workout_payloads = [p for name, p in captured_payloads if name == "WorkoutPlanDraft"]
            diet_payloads = [p for name, p in captured_payloads if name == "DietPlanDraft"]
            assert workout_payloads and workout_payloads[-1]["revision_feedback"] == feedback
            assert diet_payloads and diet_payloads[-1]["revision_feedback"] == feedback

            latest_preview = adapter.updated_cards[-1][1]
            assert f"第 {round_idx} 轮调整" in latest_preview.markdown_body
            assert feedback in latest_preview.markdown_body

        # 第 4 次点击「我要调整」被拒绝，仅保留「确认生效」按钮并提示「重新生成」
        limit_card = await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=current_preview_id,
            action_id="plan_revise",
            value={"action_id": "plan_revise"},
        )
        assert limit_card is not None
        assert "3 轮" in limit_card.markdown_body
        assert "重新生成" in limit_card.markdown_body
        assert [a.action_id for a in limit_card.actions] == ["plan_approve"]
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 6. 图执行异常 -> 失败卡片 + thread_run 为 failed，点击「重试」可恢复
# =============================================================================


async def test_m1_graph_failure_marks_thread_failed_and_retry_recovers() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_fail_{suffix}"
    form_msg_id = f"om_fail_form_{suffix}"
    extra_keys: list[str] = [f"feishu_card_action:{form_msg_id}"]

    class _ExplodingGraph:
        async def astream(self, *args: Any, **kwargs: Any):
            raise RuntimeError("模拟编排图内部异常")
            yield  # pragma: no cover

    adapter = _M1FakeFeishuAdapter(
        owner_open_id=open_id,
        is_sandbox=True,
        plan_graph=_ExplodingGraph(),
    )

    try:
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        parq_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_card_action:{parq_msg_id}")

        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=parq_msg_id,
            action_id="onboarding_submit_parq",
            value={"action_id": "onboarding_submit_parq"},
            form_value={"medical_red_flags": []},
        )
        failed_msg_id = adapter.sent_cards[-1][1]
        extra_keys.extend(
            [
                f"feishu_plan_preview:{failed_msg_id}",
                f"feishu_card_action:{failed_msg_id}",
            ]
        )
        await adapter.wait_for_background_tasks()

        failed_card = adapter.updated_cards[-1][1]
        assert failed_card.theme == "orange"
        assert "生成失败" in failed_card.markdown_body
        assert [a.action_id for a in failed_card.actions] == ["plan_retry"]

        async with AsyncSessionLocal() as session:
            run_1 = await session.get(ThreadRun, f"thr_feishu_{open_id}_1")
            assert run_1 is not None
            assert run_1.status == "failed"

        # 恢复正常编排图并点击「重试」
        adapter._plan_graph = build_plan_generation_graph()
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=failed_msg_id,
            action_id="plan_retry",
            value={"action_id": "plan_retry"},
        )
        retry_progress_id = adapter.sent_cards[-1][1]
        extra_keys.extend(
            [
                f"feishu_plan_preview:{retry_progress_id}",
                f"feishu_card_action:{retry_progress_id}",
            ]
        )
        await adapter.wait_for_background_tasks()

        recovered_preview = adapter.updated_cards[-1][1]
        assert "方案预览" in recovered_preview.title
        assert [a.action_id for a in recovered_preview.actions] == ["plan_approve", "plan_revise"]

        async with AsyncSessionLocal() as session:
            run_2 = await session.get(ThreadRun, f"thr_feishu_{open_id}_2")
            assert run_2 is not None
            assert run_2.status == "awaiting_approval"
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 7. 自定义菜单分派与白名单 + 图片表情回复容错 + 已有计划不拉进建档
# =============================================================================


async def test_m1_bot_menu_dispatch_whitelist_and_existing_plan_guard() -> None:
    from lark_oapi.api.application.v6.model.p2_application_bot_menu_v6 import P2ApplicationBotMenuV6

    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_menu_{suffix}"
    user_id = f"feishu_{open_id}"
    adapter = _M1FakeFeishuAdapter(owner_open_id=open_id, is_sandbox=True)
    extra_keys: list[str] = []

    try:
        # 1. 无计划时点击 menu_today_plan -> 引导建档表单
        evt_1 = f"evt_menu_1_{suffix}"
        extra_keys.append(f"feishu_menu:{evt_1}")
        card_no_plan = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_today_plan",
            event_id=evt_1,
        )
        assert card_no_plan is not None
        assert card_no_plan.body_elements is not None

        # 相同 event_id 去重
        dup_menu = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_today_plan",
            event_id=evt_1,
        )
        assert dup_menu is None

        # 非主人菜单点击被忽略
        stranger_menu = await adapter.handle_bot_menu_async(
            open_id="ou_stranger_menu",
            event_key="menu_start",
            event_id=f"evt_stranger_{suffix}",
        )
        assert stranger_menu is None

        # menu_log_meal / menu_open_workbook / menu_weekly_review
        meal_card = await adapter.handle_bot_menu_async(open_id=open_id, event_key="menu_log_meal")
        assert meal_card is not None and "记一餐" in meal_card.title

        wb_card = await adapter.handle_bot_menu_async(
            open_id=open_id, event_key="menu_open_workbook"
        )
        assert wb_card is not None and "尚未创建" in wb_card.title
        assert "完成建档并确认方案后会自动创建" in wb_card.markdown_body

        wr_card = await adapter.handle_bot_menu_async(
            open_id=open_id, event_key="menu_weekly_review"
        )
        assert (
            wr_card is not None
            and "暂无可复盘计划" in wr_card.title
            and "完成建档并确认方案" in wr_card.markdown_body
        )

        # 2. 为用户写入生效计划 -> menu_today_plan 返回今日课表；普通文字不拉进建档
        profile = UserProfile(
            gender="male",
            age=28,
            height_cm=175.0,
            weight_kg=75.0,
            goal="fat_loss",
            days_per_week=3,
            timezone="Asia/Shanghai",
            parq_confirmed=True,
            medical_red_flags=[],
        )
        policy, _ = build_goal_policy(profile)
        workout_plan = WorkoutPlan(
            summary="三分化减脂计划",
            weekly_schedule=[
                DailyWorkout(
                    day_index=d,
                    focus=f"Day {d} 综合训练",
                    exercises=[
                        ExerciseItem(
                            exercise_id="barbell_bench_press",
                            name="杠铃卧推",
                            target_muscles=["chest"],
                            sets=4,
                            reps_min=8,
                            reps_max=10,
                            rest_seconds=90,
                        )
                    ],
                )
                for d in range(1, 8)
            ],
        )
        diet_plan = DietPlan(
            target_calories=2000.0,
            actual_calories=2000.0,
            protein_g=140.0,
            carbs_g=200.0,
            fat_g=60.0,
            meals=[],
        )
        async with AsyncSessionLocal() as session:
            await ensure_user(session, user_id, is_sandbox=True)
            await upsert_user_profile(session, user_id, profile)
            session.add(
                ActivePlan(
                    id=f"pln_m1_{suffix}",
                    user_id=user_id,
                    thread_id=f"thr_seed_{suffix}",
                    status="active",
                    plan_version=1,
                    is_fallback=False,
                    goal_policy=policy.model_dump(mode="json"),
                    workout_plan=workout_plan.model_dump(mode="json"),
                    diet_plan=diet_plan.model_dump(mode="json"),
                    bmr=Decimal("1680.0"),
                    tdee_target=Decimal("2000.0"),
                )
            )
            await session.commit()

        today_card = await adapter.handle_bot_menu_async(
            open_id=open_id,
            event_key="menu_today_plan",
        )
        assert today_card is not None
        assert "今日课表" in today_card.title
        assert "杠铃卧推" in today_card.markdown_body

        # 已有生效计划的普通问候 -> 返回帮助卡片，不拉进建档表单
        hello_msg_id = f"om_active_hello_{suffix}"
        extra_keys.append(f"feishu_msg:{hello_msg_id}")
        await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=hello_msg_id,
            text="你好呀",
        )
        help_card = adapter.updated_cards[-1][1]
        assert help_card.body_elements is None
        assert "Pulse-Coach 私人教练" in help_card.title

        # 通过事件分发器验证 register_p2_application_bot_menu_v6 已正确注册并走白名单
        handler = _build_feishu_event_handler(
            asyncio.get_running_loop(),
            adapter,
            owner_open_id=open_id,
        )
        menu_proc = handler._processorMap["p2.application.bot.menu_v6"]
        sent_before = len(adapter.sent_cards)
        menu_proc.do(
            P2ApplicationBotMenuV6(
                {
                    "header": {"event_id": f"evt_stranger_ws_{suffix}"},
                    "event": {
                        "operator": {"operator_id": {"open_id": "ou_stranger_ws"}},
                        "event_key": "menu_log_meal",
                    },
                }
            )
        )
        await asyncio.sleep(0.05)
        assert len(adapter.sent_cards) == sent_before

        evt_ws = f"evt_owner_ws_{suffix}"
        extra_keys.append(f"feishu_menu:{evt_ws}")
        menu_proc.do(
            P2ApplicationBotMenuV6(
                {
                    "header": {"event_id": evt_ws},
                    "event": {
                        "operator": {"operator_id": {"open_id": open_id}},
                        "event_key": "menu_log_meal",
                    },
                }
            )
        )
        await asyncio.sleep(0.1)
        assert len(adapter.sent_cards) == sent_before + 1
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


async def test_m1_image_reaction_failure_does_not_block_diet_preview() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_img_{suffix}"
    img_msg_id = f"om_img_fail_{suffix}"
    adapter = _M1FakeFeishuAdapter(
        owner_open_id=open_id,
        is_sandbox=True,
        fail_reaction=True,
    )
    extra_keys: list[str] = [f"feishu_msg:{img_msg_id}"]

    try:
        reply = await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=img_msg_id,
            text="",
            image_key="img_v3_reaction_err",
        )
        assert reply is not None
        assert reply.card_type == "diet_preview"
        assert adapter.reactions == [(img_msg_id, FEISHU_IMAGE_ACK_EMOJI)]
        # 图片消息不发占位卡片，而是完成后直接发新预览卡片并缓存预览
        assert len(adapter.updated_cards) == 0
        assert len(adapter.sent_cards) == 1
        preview_card_id = adapter.sent_cards[0][1]
        extra_keys.append(f"feishu_diet_preview:{preview_card_id}")
        assert adapter.sent_cards[0][2].title == "餐食热量识别预览"
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)


# =============================================================================
# 8. 回归：已有计划快路防误伤、无计划 #telemetry 放行、内部异常脱敏与 SSE detail 契约
# =============================================================================


async def test_m1_routing_guards_active_plan_fast_paths_and_no_plan_telemetry() -> None:
    suffix = uuid4().hex[:8]
    active_open_id = f"ou_m1_act_{suffix}"
    active_user_id = f"feishu_{active_open_id}"
    noplan_open_id = f"ou_m1_nop_{suffix}"

    active_adapter = _M1FakeFeishuAdapter(owner_open_id=active_open_id, is_sandbox=True)
    noplan_adapter = _M1FakeFeishuAdapter(owner_open_id=noplan_open_id, is_sandbox=True)
    active_keys: list[str] = []
    noplan_keys: list[str] = []

    try:
        # 构造已有生效计划用户
        profile = UserProfile(
            gender="male",
            age=28,
            height_cm=175.0,
            weight_kg=75.0,
            goal="fat_loss",
            days_per_week=3,
            timezone="Asia/Shanghai",
            parq_confirmed=True,
            medical_red_flags=[],
        )
        policy, _ = build_goal_policy(profile)
        workout_plan = WorkoutPlan(
            summary="三分化减脂计划",
            weekly_schedule=[
                DailyWorkout(
                    day_index=1,
                    focus="上肢推举",
                    exercises=[
                        ExerciseItem(
                            exercise_id="barbell_bench_press",
                            name="杠铃卧推",
                            target_muscles=["chest"],
                            sets=4,
                            reps_min=8,
                            reps_max=10,
                            rest_seconds=90,
                        )
                    ],
                )
            ],
        )
        diet_plan = DietPlan(
            target_calories=2000.0,
            actual_calories=2000.0,
            protein_g=140.0,
            carbs_g=200.0,
            fat_g=60.0,
            meals=[],
        )
        async with AsyncSessionLocal() as session:
            await ensure_user(session, active_user_id, is_sandbox=True)
            await upsert_user_profile(session, active_user_id, profile)
            session.add(
                ActivePlan(
                    id=f"pln_rt_{suffix}",
                    user_id=active_user_id,
                    thread_id=f"thr_rt_{suffix}",
                    status="active",
                    plan_version=1,
                    is_fallback=False,
                    goal_policy=policy.model_dump(mode="json"),
                    workout_plan=workout_plan.model_dump(mode="json"),
                    diet_plan=diet_plan.model_dump(mode="json"),
                    bmr=Decimal("1680.0"),
                    tdee_target=Decimal("2000.0"),
                )
            )
            await session.commit()

        # 1. 已有计划发送「我今天开始有点累」-> 走疲劳调课，不得误入建档
        m1 = f"om_act_fatigue_{suffix}"
        active_keys.append(f"feishu_msg:{m1}")
        r1 = await active_adapter.handle_feishu_message_async(
            open_id=active_open_id,
            message_id=m1,
            text="我今天开始有点累",
        )
        assert r1 is not None
        assert r1.intent == "telemetry"
        assert r1.card_type == "readiness"
        assert active_adapter.updated_cards[-1][1].body_elements is None

        # 2. 已有计划发送「记住我不爱吃香菜，今天开始减脂」-> 走记忆沉淀，不得误入建档
        m2 = f"om_act_mem_{suffix}"
        active_keys.append(f"feishu_msg:{m2}")
        r2 = await active_adapter.handle_feishu_message_async(
            open_id=active_open_id,
            message_id=m2,
            text="记住我不爱吃香菜，今天开始减脂",
        )
        assert r2 is not None
        assert r2.intent == "memory_saved"
        assert active_adapter.updated_cards[-1][1].body_elements is None

        # 3. 已有计划发送「重新生成计划」-> 明确重建意图，返回建档表单卡片
        m3 = f"om_act_rebuild_{suffix}"
        active_keys.append(f"feishu_msg:{m3}")
        await active_adapter.handle_feishu_message_async(
            open_id=active_open_id,
            message_id=m3,
            text="重新生成计划",
        )
        rebuild_card = active_adapter.updated_cards[-1][1]
        assert rebuild_card.body_elements is not None
        assert any(el.get("tag") == "form" for el in rebuild_card.body_elements)

        # 4. 无计划用户发送「#telemetry sleep=7」-> 仍走体征流程，不被建档拦截
        m4 = f"om_nop_tele_{suffix}"
        noplan_keys.append(f"feishu_msg:{m4}")
        r4 = await noplan_adapter.handle_feishu_message_async(
            open_id=noplan_open_id,
            message_id=m4,
            text="#telemetry sleep=7",
        )
        assert r4 is not None
        assert r4.intent == "telemetry"
        assert r4.card_type == "readiness"
        assert noplan_adapter.updated_cards[-1][1].body_elements is None
    finally:
        await _cleanup_m1_user(active_open_id, extra_keys=active_keys)
        await _cleanup_m1_user(noplan_open_id, extra_keys=noplan_keys)


async def test_m1_internal_exception_sanitized_in_card_and_sse_error_event(
    api_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 AppException 内部异常原文严禁泄露到飞书失败卡片或 SSE error 事件，且 SSE 保留 detail。"""
    from app.main import app

    suffix = uuid4().hex[:8]
    open_id = f"ou_m1_leak_{suffix}"
    form_msg_id = f"om_leak_form_{suffix}"
    session_key = f"sse_leak_{suffix}"
    sbx_user_id = f"sbx_{session_key}"
    extra_keys = [f"feishu_card_action:{form_msg_id}"]
    secret_err = "postgresql://u:secret@db:5432/x"

    class _LeakyGraph:
        async def astream(self, *args: Any, **kwargs: Any):
            raise RuntimeError(secret_err)
            yield  # pragma: no cover

    leaky_graph = _LeakyGraph()
    adapter = _M1FakeFeishuAdapter(
        owner_open_id=open_id,
        is_sandbox=True,
        plan_graph=leaky_graph,
    )

    try:
        # 1. 飞书侧：失败卡片不得包含 secret 或 postgresql://，统一显示「服务内部异常」
        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=form_msg_id,
            action_id="onboarding_submit_profile",
            value={"action_id": "onboarding_submit_profile"},
            form_value=_valid_onboarding_form(),
        )
        parq_msg_id = adapter.sent_cards[-1][1]
        extra_keys.append(f"feishu_card_action:{parq_msg_id}")

        await adapter.handle_card_action_async(
            open_id=open_id,
            open_message_id=parq_msg_id,
            action_id="onboarding_submit_parq",
            value={"action_id": "onboarding_submit_parq"},
            form_value={"medical_red_flags": []},
        )
        progress_msg_id = adapter.sent_cards[-1][1]
        extra_keys.extend(
            [
                f"feishu_plan_preview:{progress_msg_id}",
                f"feishu_card_action:{progress_msg_id}",
            ]
        )
        await adapter.wait_for_background_tasks()

        failed_card = adapter.updated_cards[-1][1]
        assert failed_card.theme == "orange"
        assert "服务内部异常" in failed_card.markdown_body
        assert "secret" not in failed_card.markdown_body
        assert "postgresql://" not in failed_card.markdown_body

        # 2. HTTP SSE 侧：error 事件同样脱敏且始终保留 detail 字段（值为 null）
        monkeypatch.setattr(app.state, "plan_graph", leaky_graph, raising=False)
        resp = await api_client.post(
            "/api/v1/plans/generate",
            json={"message": "男28岁，想减脂，确认无高危病史"},
            headers={"X-Sandbox-Mode": "true", "X-Sandbox-Session": session_key},
        )
        assert resp.status_code == 200
        assert "secret" not in resp.text
        assert "postgresql://" not in resp.text

        events = [
            json.loads(line.removeprefix("data: "))
            for line in resp.text.splitlines()
            if line.startswith("data: ")
        ]
        err_events = [e for e in events if e["type"] == "error"]
        assert len(err_events) == 1
        err_payload = err_events[0]["payload"]
        assert err_payload["message"] == "服务内部异常"
        assert "detail" in err_payload
        assert err_payload["detail"] is None
    finally:
        await _cleanup_m1_user(open_id, extra_keys=extra_keys)
        async with AsyncSessionLocal() as session:
            await session.execute(delete(User).where(User.id == sbx_user_id))
            await session.commit()
